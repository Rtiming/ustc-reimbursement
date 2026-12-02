"""Synthetic write lifecycle: no browser and no financial requests."""
import copy
import hashlib
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'tools')]
from assistant_api import AssistantService, atomic_json, read_json
from finance_native_stage import command, digest, run, verify_ack
from finance_transport_policy import check_dispatch
from reimburse import acknowledge


class NativeStageTests(unittest.TestCase):
    def test_case_payment_read_interval_is_bounded_and_defaults_to_zero(self):
        from finance_business_api import payment_read_interval
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'case.json';atomic_json(path,{'material_context':{}})
            self.assertEqual(payment_read_interval(path),0)
            for value in [0,200,1000,2000,-1,3000,'1000',True]:
                atomic_json(path,{'material_context':{'finance_read_policy':{'payment_binding_interval_ms':value}}})
                if type(value)is int and value in {0,200,1000,2000}:self.assertEqual(payment_read_interval(path),value)
                else:
                    with self.subTest(value=value),self.assertRaises(ValueError):payment_read_interval(path)

    def test_case_read_recovery_count_is_bounded_and_defaults_to_zero(self):
        from finance_business_api import payment_read_recoveries
        import tempfile
        with tempfile.TemporaryDirectory()as folder:
            path=Path(folder)/'case.json';atomic_json(path,{})
            self.assertEqual(payment_read_recoveries(path),0)
            for value in [0,1,2,3,-1,True,'2']:
                atomic_json(path,{'material_context':{'finance_read_policy':{'payment_read_recovery_attempts':value}}})
                if type(value)is int and value in {0,1,2}:self.assertEqual(payment_read_recoveries(path),value)
                else:
                    with self.subTest(value=value),self.assertRaises(ValueError):payment_read_recoveries(path)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); self.service = AssistantService(self.root, [self.root])
        self.service.new_case('fixture')
        self.bundle, self.paths = self.service.resolve('fixture')
        self.form = read_json(self.paths['form'])
        self.form.update(serial='123', amount='10.00', expected_userid='TEST001',
            basic={'teacher_id':'100','teacher_name':'Teacher','fields':{'t-abst':'New',
                't-req_mobile':'13800000000','t-is_have_changefee':'N','t-td_point':'退单地点'}})
        atomic_json(self.paths['form'], self.form)
        self.folder = self.root/'job'; self.folder.mkdir()
        self.request = {'case_id':'fixture','operation':'stage','parameters':{'stage':'basic','tab_id':'7'},
                        'execute':True,'request_id':'fixture-request'}
        self.calls = []
        self.input = self.folder/'native-stage-input.json'; self.output = self.folder/'output.json'
        self.pending = self.paths['state'].parent/'pending_write.json'
        self.prepare = {'ok':True,'complete':True,'action':'basic-prepare','case_id':'fixture','serial':'123',
            'expected_userid':'TEST001','business_transport':'native_http','system_write':False,'save_dispatched':False,
            'definition_sha256':read_json(ROOT/'data/finance_basic_contract.json')['definition_sha256'],
            'bill':{'t.status':'-99','t.lc_finish':'F'},'original':{'t.abst':'Old','t.untouched':'Keep'},
            'changes':{'t.abst':'New'},'teacher':{'id':'100','name':'Teacher','department':'Unit'}}

    def runtime(self, args):
        script = Path(args[2]).read_text(); self.calls.append(script)
        if script.rsplit('return await ',1)[-1].startswith('reimbursementBasicPrepare('):
            self.assertFalse(self.pending.exists())
            body = self.prepare
        else:
            self.assertTrue(self.pending.exists())
            previous = read_json(self.pending)
            self.assertEqual(previous['verification']['prepare_sha256'],digest(self.folder/'native-stage-prepare.json'))
            body = {'action':'basic-save','state':'unknown_save_readback_required','save_dispatched':True,
                    'case_id':'fixture','serial':'123','expected_userid':'TEST001'}
        atomic_json(Path(args[args.index('--output')+1]), {'phase':'script_completed',
            'executed_at_utc':datetime.now(timezone.utc).isoformat(),'result':body})
        return SimpleNamespace(returncode=0)

    def execute(self):
        command(self.service,self.request,self.folder)
        with patch('operator_support.check',return_value={'ok':True}):
            return run(self.input,self.output,runtime=self.runtime)

    def readback(self):
        saved = datetime.fromisoformat(read_json(self.output)['executed_at_utc'])
        return {'phase':'script_completed','executed_at_utc':(saved+timedelta(seconds=2)).isoformat(),
            'dispatch_intent_at_utc':(saved+timedelta(seconds=1)).isoformat(),
            'result':{'ok':True,'complete':True,'business_transport':'native_http','action':'bill-read','domain':'basic',
                'system_write':False,'case_id':'fixture','serial':'123','expected_userid':'TEST001',
                'bill':{'t.serial_no':'123','t.REQ_INFO':'TEST001-Fixture','t.total_amt':'10.00'},
                'sections':[{'funcno':'60','kind':'form','rows':[{'ABST':'New','UNTOUCHED':'Keep'}]}]}}

    def test_formal_command_and_policy_only_allow_migrated_stage(self):
        args = self.service.command(self.request,self.folder)
        self.assertEqual(args[1],str(ROOT/'tools/finance_native_stage.py'))
        self.assertNotIn('run_case.py',' '.join(args)); check_dispatch(self.request)
        check_dispatch({**self.request,'parameters':{'stage':'notes'}})
        with self.assertRaises(ValueError):check_dispatch({**self.request,'parameters':{'stage':'review'}})

    def test_pending_overview_uses_http_domain_readback(self):
        self.execute()
        action=self.service.overview('fixture')['next_action']
        self.assertEqual((action['tool'],action['action'],action['domain']),('reimbursement_business','bill-read','basic'))

    def test_pending_overview_explains_fresh_interface_without_changing_write(self):
        self.execute()
        pending, saved = self.pending.read_bytes(), self.output.read_bytes()
        plan = self.service.overview('fixture')['interface_recovery']
        self.assertEqual((plan['case_id'],plan['serial']),('fixture','123'))
        self.assertTrue(plan['guidance_only']); self.assertTrue(plan['pending_preserved'])
        self.assertFalse(plan['system_write']); self.assertFalse(plan['automatic_retry'])
        steps=plan['steps']
        opened=next(x for x in steps if x['arguments'].get('action')=='new-interface')
        self.assertEqual(opened['arguments']['tab_id'],'7')
        self.assertTrue(opened['arguments']['separate_window'])
        ensured=next(x for x in steps if x['arguments'].get('action')=='ensure')
        self.assertNotIn('tab_id',ensured['arguments'])
        self.assertNotIn('expected_userid',ensured['arguments'])
        self.assertTrue(ensured['needed_inputs'])
        checked=next(x for x in steps if x['arguments'].get('action')=='check-backend')
        self.assertEqual(checked['arguments']['expected_userid'],'TEST001')
        self.assertNotIn('tab_id',checked['arguments'])
        self.assertEqual(steps[-1]['arguments']['domain'],'basic')
        self.assertNotIn('tab_id',steps[-1]['arguments'])
        # New-page steps must be accepted by the formal dispatcher once the
        # actual returned tab is supplied; they do not carry stale identity args.
        for step in [opened,ensured,checked]:
            args={k:v for k,v in step['arguments'].items() if k not in {'case_id','execute'}}
            if step is not opened:args['tab_id']='8'
            self.service.command(self.request | {'operation':'access','parameters':args,
                'execute':step['arguments']['execute']},self.folder)
        self.assertEqual(self.pending.read_bytes(),pending)
        self.assertEqual(self.output.read_bytes(),saved)
        with patch.object(self.service,'active_jobs',return_value=[{'job_id':'original','status':'running'}]):
            overview=self.service.overview('fixture')
        self.assertNotIn('interface_recovery',overview)
        self.assertEqual(overview['next_action']['tool'],'reimbursement_result')

    def test_interface_recovery_keeps_special_reader_and_rejects_other_case(self):
        from finance_native_stage import interface_recovery_plan
        self.execute()
        pending, source=read_json(self.pending),read_json(self.input)
        funding_pending={**pending,'operation':'step:funding',
                         'verification':{**pending['verification'],'stage':'funding'}}
        plan=interface_recovery_plan(funding_pending,{**source,'stage':'funding'},own_reader=True)
        self.assertEqual(plan['steps'][-1]['arguments']['action'],'funding-prepare')
        self.assertNotIn('domain',plan['steps'][-1]['arguments'])
        for change in [{'case_id':'other'},{'serial':'456'},{'stage':'unknown'},{'stage':'funding'},{'schema':'other'}]:
            with self.assertRaises(ValueError):interface_recovery_plan(pending,{**source,**change})

    def test_backend_check_is_fixed_readonly_and_not_arbitrary_transport(self):
        request={**self.request,'operation':'access','execute':False,
                 'parameters':{'action':'check-backend','tab_id':'7','expected_userid':'TEST001'}}
        args=self.service.command(request,self.folder)
        self.assertEqual(args[1],str(ROOT/'tools/finance_backend_health.py'))
        for change in [{'execute':True},{'parameters':{**request['parameters'],'query':'anything'}}]:
            with self.assertRaises(ValueError):self.service.command({**request,**change},self.folder)

    def test_preview_has_no_runtime_or_pending(self):
        command(self.service,{**self.request,'execute':False},self.folder)
        self.assertEqual(run(self.input,self.output,runtime=lambda args:self.fail('runtime called')),0)
        self.assertFalse(self.pending.exists()); self.assertFalse(read_json(self.output)['system_write'])

    def test_file_count_repair_requires_matching_original_case_receipt(self):
        from finance_native_create import ref
        proof=self.root/'original-fields.json'
        data={'phase':'script_completed','result':{'ok':True,'complete':True,'action':'bill-read','domain':'basic','system_write':False,
          'case_id':'fixture','serial':'123','expected_userid':'TEST001','bill':{'t.total_amt':'10.00'},
          'sections':[{'funcno':'60','kind':'form','rows':[{'REAL_SNO':'TEST001','ABST':'New','LC_ACCEPTER':'100','FILE_NUM':'11'}]}]}}
        atomic_json(proof,data);case=read_json(self.paths['case']);case.setdefault('material_context',{})['basic_file_count_repair_source']=ref(proof);atomic_json(self.paths['case'],case)
        command(self.service,self.request,self.folder)
        self.assertEqual(read_json(self.input)['protected_file_count_repair']['original_count'],'11')
        data['result']['serial']='999';atomic_json(proof,data)
        case['material_context']['basic_file_count_repair_source']=ref(proof);atomic_json(self.paths['case'],case)
        other=self.root/'other-job';other.mkdir()
        with self.assertRaises(ValueError):command(self.service,self.request,other)

    def test_partial_count_repair_preserves_every_other_saved_field(self):
        self.prepare['original']['t.file_num']='14';self.prepare['changes']['t.file_num']='11'
        self.execute();c=read_json(self.input);c['protected_file_count_repair']={'original_count':'11'};atomic_json(self.input,c)
        pending=read_json(self.pending);pending['verification']['input_sha256']=digest(self.input)
        saved=read_json(self.output);saved['result'].update(ok=True,state='saved_independent_readback_required');atomic_json(self.output,saved)
        r=self.readback();r['result']['sections'][0]['rows'][0]['FILE_NUM']='14'
        self.assertEqual(verify_ack(self.paths,pending,r,'staged')['outcome'],'staged')
        from reimburse import acknowledge
        atomic_json(self.pending,pending);receipt=self.root/'partial-read.json';atomic_json(receipt,r)
        self.assertTrue(acknowledge(self.paths,receipt,'全部字段已保存，仅学校附件数量保留原值','staged')['ok'])
        self.assertEqual(read_json(self.folder/'operator_readback_ack.json')['native_stage_readback']['outcome'],'staged')
        r['result']['sections'][0]['rows'][0]['UNTOUCHED']='Wrong'
        with self.assertRaises(ValueError):verify_ack(self.paths,pending,r,'staged')

    def test_formal_worker_command_runs_from_unrelated_directory(self):
        args=command(self.service,{**self.request,'execute':False},self.folder)
        result=subprocess.run(args,cwd=self.root,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(read_json(self.output)['business_transport'],'native_http')
        self.assertFalse(self.pending.exists())

    def test_offline_preview_reports_missing_identity_but_execution_rejects(self):
        self.form.pop('expected_userid');atomic_json(self.paths['form'],self.form)
        with patch.dict('os.environ',{},clear=True):
            command(self.service,{**self.request,'execute':False,'parameters':{'stage':'basic'}},self.folder)
            run(self.input,self.output,runtime=lambda args:self.fail('preview must not access browser'))
            self.assertEqual(read_json(self.output)['needed_inputs'],['expected_userid','tab_id'])
            other=self.root/'execute';other.mkdir()
            with self.assertRaisesRegex(ValueError,'expected_userid'):command(self.service,self.request,other)

    def test_pending_precedes_single_save_and_new_request_cannot_replay(self):
        self.assertEqual(self.execute(),0); self.assertEqual(len(self.calls),2)
        with self.assertRaisesRegex(ValueError,'原写入'):run(self.input,self.output,runtime=self.runtime)
        self.assertEqual(len(self.calls),2)
        second = self.root/'second'; second.mkdir()
        command(self.service,{**self.request,'request_id':'new-request'},second)
        with self.assertRaisesRegex(ValueError,'原写入'):run(second/'native-stage-input.json',second/'output.json',runtime=self.runtime)

    def test_after_dispatch_exception_keeps_original_intent(self):
        def interrupted(args):
            if self.pending.exists():raise RuntimeError('connection lost')
            return self.runtime(args)
        command(self.service,self.request,self.folder)
        with patch('operator_support.check',return_value={'ok':True}), self.assertRaises(RuntimeError):
            run(self.input,self.output,runtime=interrupted)
        self.assertTrue(self.pending.exists())

    def test_frozen_adapter_cannot_be_replaced_before_execution_or_ack(self):
        command(self.service,self.request,self.folder)
        adapter=self.folder/'native-stage-adapter.js';original=adapter.read_text()
        adapter.write_text(original+'\n// changed\n')
        with self.assertRaisesRegex(ValueError,'适配器源码'):run(self.input,self.output,runtime=self.runtime)
        self.assertFalse(self.pending.exists());self.assertEqual(self.calls,[])
        adapter.write_text(original,encoding='utf-8',newline='\n')
        with patch('operator_support.check',return_value={'ok':True}):run(self.input,self.output,runtime=self.runtime)
        adapter.write_text(original+'\n// changed after save\n')
        with self.assertRaisesRegex(ValueError,'源码快照'):verify_ack(self.paths,read_json(self.pending),self.readback(),'saved')
        self.assertTrue(self.pending.exists())

    def test_approved_and_changed_form_fail_before_intent(self):
        self.prepare['bill']={'t.status':'10','t.lc_finish':'T'}
        with self.assertRaises(ValueError):self.execute()
        self.assertFalse(self.pending.exists()); self.assertEqual(len(self.calls),1)
        self.form['amount']='20.00'; atomic_json(self.paths['form'],self.form)
        with self.assertRaises(ValueError):run(self.input,self.output,runtime=self.runtime)
        self.assertEqual(len(self.calls),1)

    def test_independent_readback_acknowledges_unknown_save_without_replay(self):
        self.execute(); read=self.folder/'read.json'; atomic_json(read,self.readback())
        acknowledge(self.paths,read,'All fields independently verified','saved')
        self.assertFalse(self.pending.exists())
        self.assertIn('basic',read_json(self.paths['state'])['operator_verified_stages'])
        proof=read_json(self.folder/'operator_readback_ack.json')['native_stage_readback']
        self.assertEqual(proof['verified_fields'],2); self.assertEqual(len(self.calls),2)

    def test_partial_foreign_old_or_changed_readback_never_clears_pending(self):
        self.execute()
        for kind in ['partial','foreign','amount','comma','untouched','zero','changed','old','save','form_sha','case']:
            with self.subTest(kind=kind):
                r=self.readback(); previous=read_json(self.pending)
                if kind=='partial':r['result']['complete']=False
                if kind=='foreign':r['result']['expected_userid']='OTHER'
                if kind=='amount':r['result']['bill']['t.total_amt']='11.00'
                if kind=='comma':r['result']['bill']['t.total_amt']='1,0.00'
                if kind=='untouched':r['result']['sections'][0]['rows'][0]['UNTOUCHED']='Changed'
                if kind=='zero':r['result']['sections'][0]['rows'][0]['UNTOUCHED']=0
                if kind=='changed':r['result']['sections'][0]['rows'][0]['ABST']='Old'
                if kind=='old':r['executed_at_utc']='2020-01-01T00:00:00+00:00'
                if kind=='save':r['result']['action']='basic-save'
                if kind=='form_sha':previous['verification']['form_sha256']='0'*64
                if kind=='case':previous['case_id']='other'
                atomic_json(self.pending,previous); read=self.folder/'read.json';atomic_json(read,r)
                with self.assertRaises(ValueError):acknowledge(self.paths,read,'Checked','saved')
                self.assertTrue(self.pending.exists())
                previous['case_id']='fixture';previous['verification']['form_sha256']=digest(self.paths['form']);atomic_json(self.pending,previous)

    def test_unchanged_data_does_not_prove_unknown_write_not_applied(self):
        self.execute(); r=self.readback();r['result']['sections'][0]['rows'][0]['ABST']='Old'
        with self.assertRaises(ValueError):verify_ack(self.paths,read_json(self.pending),r,'not_applied')

    def test_completed_basic_response_and_every_original_field_unchanged(self):
        self.execute();s=read_json(self.output);s['result'].update(ok=True,complete=True,state='saved_independent_readback_required',requests=[{'status':'received'}]);atomic_json(self.output,s)
        r=self.readback();r['result']['sections'][0]['rows'][0]['ABST']='Old'
        self.assertEqual(verify_ack(self.paths,read_json(self.pending),r,'not_applied')['outcome'],'not_applied')
        for mode in ['unknown_request','changed_other_field','incomplete_response']:
            bad=copy.deepcopy(r);saved=copy.deepcopy(s)
            if mode=='unknown_request':saved['result']['requests'][0]['status']='unknown'
            elif mode=='changed_other_field':bad['result']['sections'][0]['rows'][0]['UNTOUCHED']='Changed'
            else:saved['phase']='dispatched'
            atomic_json(self.output,saved)
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_ack(self.paths,read_json(self.pending),bad,'not_applied')
        rejected={'phase':'script_completed','executed_at_utc':read_json(self.output)['executed_at_utc'],
            'result':{'action':'basic-save','case_id':'fixture','serial':'123',
            'expected_userid':'TEST001','state':'rejected_before_save','save_dispatched':False}}
        atomic_json(self.output,rejected)
        self.assertEqual(verify_ack(self.paths,read_json(self.pending),r,'not_applied')['outcome'],'not_applied')
        rejected['result']['case_id']='other';atomic_json(self.output,rejected)
        with self.assertRaises(ValueError):verify_ack(self.paths,read_json(self.pending),r,'not_applied')

    def test_completed_unparsed_multi_payment_requires_original_script_and_every_field_unchanged(self):
        from finance_native_stage import stage_contract
        from finance_http import source
        self.execute();c=read_json(self.input)
        c.update(stage='payments',bound_procedures=True,payments=[{'mode':'bank_transfer','person_id':'S1','name':'One','amount':'4.00'},{'mode':'bank_transfer','person_id':'S2','name':'Two','amount':'6.00'}],payments_contract=stage_contract('payments'))
        # Freeze the historical wire route that lost its reply, rather than
        # silently testing the newer native-serializer route as that old call.
        adapter=self.folder/'native-stage-adapter.js'
        legacy=source('payments')
        start=legacy.index('    let raw;\n    if(c.bound_procedures&&multiBank')
        end=legacy.index('    // 先留住原响应',start)
        legacy=legacy[:start]+"    const raw=c.bound_procedures&&!multiBank?await ReimbursementNativeProtocol.boundCall(built.http,built.save.check_func,built.save.procs,context,{}):await built.http.post('commonUpdate_responseButtonEvent.action',{cmd:command,projid:'WF_YBX',userData:JSON.stringify(buttonContext),userContext:JSON.stringify(buttonContext),async:false},'text');\n"+legacy[end:]
        adapter.write_text(legacy);c['adapter_sha256']=digest(adapter);atomic_json(self.input,c)
        original={'19':[{'BX_AMT':'10.00','YT_AMT':'0.00','WT_AMT':'10.00','CLR_AMT':'0.00'}],'22':[{'SNO':'S1','SNAME':'One','AMOUNT':'0.00','KEY':'key1'}]}
        target={'19':[dict(original['19'][0],YT_AMT='10.00',WT_AMT='0.00')],'22':[dict(original['22'][0],AMOUNT='4.00'),{'SNO':'S2','SNAME':'Two','AMOUNT':'6.00','KEY':'key2'}]}
        plan={**self.prepare,'action':'payments-prepare','original':original,'changes':target,'bank_bindings':[{'person_id':'S1'},{'person_id':'S2'}],'bank_check_flag':'F','card_bindings':[],'corporate_bindings':[],'definition_sha256':c['payments_contract']['definition_sha256']}
        atomic_json(self.folder/'native-stage-prepare.json',{'result':plan})
        pending=read_json(self.pending);pending['operation']='step:payments';pending['verification'].update(stage='payments',input_sha256=digest(self.input),prepare_sha256=digest(self.folder/'native-stage-prepare.json'));atomic_json(self.pending,pending)
        keys=['original','changes','definition_sha256','bank_bindings','bank_check_flag','card_bindings','corporate_bindings']
        config={**c,'expected_plan':{k:plan[k]for k in keys}};script=self.output.with_suffix('.js');script.write_text('(async()=>{\n'+adapter.read_text()+'\nreturn await reimbursementPaymentsSave('+json.dumps(config,ensure_ascii=False)+');\n})()')
        saved=read_json(self.output);saved.update(script=str(script),source_sha256=digest(script));saved['result']={'ok':False,'complete':False,'action':'payments-save','case_id':c['case_id'],'serial':c['serial'],'expected_userid':c['expected_userid'],'system_write':True,'save_dispatched':True,'state':'unknown_save_readback_required','error':'NATIVE_PROTOCOL_RESPONSE_UNKNOWN','prepared':plan,'card_selection':None,'corporate_resolution':[],'requests':[{'endpoint':'loadDefinition.action','status':'received'},{'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'}]};atomic_json(self.output,saved)
        observed=self.readback();observed['result'].update(domain='payments',sections=[{'funcno':no,'kind':'form','rows':rows}for no,rows in original.items()])
        proof=verify_ack(self.paths,pending,observed,'not_applied');self.assertTrue(proof['completed_response_original_unchanged']);self.assertTrue(proof['original_save_dispatched']);self.assertTrue(self.pending.exists())
        for mode in ['timeout','script_changed','unfinished','bank_check','changed_field','missing_section']:
            s,r=copy.deepcopy(saved),copy.deepcopy(observed)
            if mode=='timeout':s['result']['requests'][-1]['status']='unknown'
            elif mode=='script_changed':s['source_sha256']='0'*64
            elif mode=='unfinished':s['phase']='injected'
            elif mode=='bank_check':s['result']['requests'].insert(0,{'endpoint':'bankCheck_BankCheckDtl.action','status':'received'})
            elif mode=='changed_field':r['result']['sections'][1]['rows'][0]['KEY']='changed'
            else:r['result']['sections'].pop()
            atomic_json(self.output,s)
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_ack(self.paths,pending,r,'not_applied')

    def test_original_script_must_finish_before_readback_starts(self):
        self.execute();r=self.readback();saved=read_json(self.output)
        for phase in ['dispatch_intent','injected','marker_timeout']:
            atomic_json(self.output,{**saved,'phase':phase})
            with self.assertRaisesRegex(ValueError,'尚未结束'):verify_ack(self.paths,read_json(self.pending),r,'saved')
        atomic_json(self.output,saved)
        r['dispatch_intent_at_utc']=saved['executed_at_utc']
        with self.assertRaisesRegex(ValueError,'结束后'):verify_ack(self.paths,read_json(self.pending),r,'saved')


    def test_mixed_corporate_native_save_drops_only_unchanged_zero_suggestions(self):
        from finance_native_stage import verify_payments
        paid={'BANKSNAME':'Synthetic Company','BANKACNT':'123456789012','TAXPAYER_ORD':'synthetic-tax','AMOUNT':'10.00','REMARK':''}
        unused={'BANKSNAME':'Unused Issuer','BANKACNT':'999999999999','TAXPAYER_ORD':'unused-tax','AMOUNT':'0.00','REMARK':''}
        target={'22':[],'24':[paid,unused]};plan={'original':{'24':[dict(paid,AMOUNT='0.00'),unused]}}
        read={'sections':[{'funcno':'22','kind':'form','rows':[]},{'funcno':'24','kind':'form','rows':[paid]}]}
        self.assertEqual(verify_payments(target,read,plan,'saved')['verified_sections'],2)
        for mode in ['lost_paid','changed_account','formerly_paid','duplicate']:
            actual=copy.deepcopy(read);original=copy.deepcopy(plan)
            if mode=='lost_paid':actual['sections'][1]['rows']=[]
            if mode=='changed_account':actual['sections'][1]['rows'][0]['BANKACNT']='555555555555'
            if mode=='formerly_paid':original['original']['24'][1]['AMOUNT']='2.00'
            if mode=='duplicate':actual['sections'][1]['rows']=[paid,paid]
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_payments(target,actual,original,'saved')

    def test_corporate_save_can_remove_only_unused_zero_personal_suggestion(self):
        from finance_native_stage import verify_payments
        prefill={'SNO':'TEST001','SNAME':'Operator','AMOUNT':'0.00','BANKACNT':'123','KEY':'unchanged'}
        paid={'BANKSNAME':'Company','BANKACNT':'123456789012','TAXPAYER_ORD':'id','AMOUNT':'10.00'}
        target={'22':[prefill],'24':[paid]};plan={'original':copy.deepcopy(target),'bank_bindings':[]}
        observed={'sections':[{'funcno':'22','kind':'form','rows':[{k:''for k in prefill}]},{'funcno':'24','kind':'form','rows':[paid]}]}
        self.assertEqual(verify_payments(target,observed,plan,'saved')['verified_sections'],2)
        for mode in ['nonzero','planned_personal','residual_identity','no_corporate_payment']:
            t,p,r=copy.deepcopy(target),copy.deepcopy(plan),copy.deepcopy(observed)
            if mode=='nonzero':t['22'][0]['AMOUNT']='1.00';p['original']=copy.deepcopy(t)
            elif mode=='planned_personal':p['bank_bindings']=[{'person_id':'TEST001'}]
            elif mode=='residual_identity':r['sections'][0]['rows'][0]['SNO']='OTHER'
            else:t['24'][0]['AMOUNT']='0.00'
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_payments(t,r,p,'saved')

    def test_successful_save_can_clear_only_exact_unchanged_zero_transfer_placeholder(self):
        from finance_native_stage import verify_payments
        placeholder={'TRANSFER':'转其他费用','ZR_PROJ':'','AMOUNT':'0.00','PROJ_NAME':'','REMARK':''}
        target={'22':[],'994':[placeholder]};plan={'original':copy.deepcopy(target),'changes':{}}
        r={'sections':[{'funcno':'22','kind':'form','rows':[]},{'funcno':'994','kind':'form','rows':[{k:''for k in placeholder}]}]}
        self.assertEqual(verify_payments(target,r,plan,'saved')['verified_sections'],2)
        for mode in ['amount','project','label','changed','residual','not_applied']:
            t,p,read=copy.deepcopy(target),copy.deepcopy(plan),copy.deepcopy(r)
            if mode=='amount':t['994'][0]['AMOUNT']='1.00'
            elif mode=='project':t['994'][0]['ZR_PROJ']='OTHER'
            elif mode=='label':t['994'][0]['TRANSFER']='OTHER'
            elif mode=='changed':p['changes']['994']=t['994']
            elif mode=='residual':read['sections'][1]['rows'][0]['REMARK']='OTHER'
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_payments(t,read,p,'not_applied'if mode=='not_applied'else'saved')

    def test_native_context_only_failure_does_not_claim_payment_was_saved(self):
        from finance_native_stage import completed_draft_context_only
        c={'stage':'payments','serial':'123','draft_context_contract':{'schema':'fixed'},'payments':[{'mode':'bank_transfer'}]}
        plan={'bank_check_flag':'F','original':{'same':'fields'},'changes':{'same':'target'},'bank_bindings':[],'definition_sha256':'fixed'}
        raw='passlocal(0-erp_type:;0-vue_flag:N;0-update_lc_count:;0-need_turor:N;61-new_serialno:123;0-g0Serialno:123;61-lc_unikey:;pass)'
        saved={'ok':False,'state':'unknown_save_readback_required','error':'PAYMENTS_API_DRAFT_CONTEXT_KEYS','save_response':None,'prepared':plan,'draft_initialization':[{'procedure_index':0,'state':'dispatched','response':raw}],'requests':[{'endpoint':'common_callProc.action','status':'received'}]}
        code="if(keys.some(k=>!/^61-[A-Za-z0-9_.]+$/i.test(k)&&k.toUpperCase()!=='0-G0SERIALNO'))throw Error('PAYMENTS_API_DRAFT_CONTEXT_KEYS'); proof.response=raw; saveResponse={received:true"
        self.assertTrue(completed_draft_context_only(c,plan,saved,code))
        for mode in ['response_unknown','wrong_serial','actual_payment_save','bank_check','second_procedure']:
            s=copy.deepcopy(saved)
            if mode=='response_unknown':s['requests'][0]['status']='unknown'
            elif mode=='wrong_serial':s['draft_initialization'][0]['response']=raw.replace('123','456')
            elif mode=='actual_payment_save':s['save_response']={'received':True,'text':'pass'}
            elif mode=='bank_check':s['requests'].insert(0,{'endpoint':'bankCheck_BankCheckDtl.action','status':'received'})
            else:s['draft_initialization'].append({'procedure_index':1})
            with self.subTest(mode=mode):self.assertFalse(completed_draft_context_only(c,plan,s,code))

    def test_completed_payment_window_initialization_requires_exact_reply_and_no_save(self):
        from finance_native_stage import completed_payment_model_only
        raw='passlocal(0-model:synthetic)';contract={'before_load_procs':['fixed'],'before_load_empty_loan_reply_sha256':hashlib.sha256(raw.encode()).hexdigest()}
        c={'stage':'payments','payments_contract':{'before_load_procs':['fixed']},'payments':[{'mode':'bank_transfer'}]}
        plan={'bank_check_flag':'F','original':{'same':'original'},'changes':{},'bank_bindings':[],'definition_sha256':'fixed'}
        saved={'ok':False,'error':'PAYMENTS_API_BEFORE_LOAD_KEYS','save_response':None,'prepared':plan,'payment_initialization':[{'procedure_index':0,'state':'dispatched','response':raw}],'requests':[{'endpoint':'common_callProc.action','status':'received'}]}
        with patch('finance_native_stage.stage_contract',return_value=contract):
            self.assertTrue(completed_payment_model_only(c,plan,saved))
            for mode in ['unknown','other_reply','actual_save','extra_binding']:
                s=copy.deepcopy(saved)
                if mode=='unknown':s['requests'][0]['status']='unknown'
                elif mode=='other_reply':s['payment_initialization'][0]['response']='different'
                elif mode=='actual_save':s['save_response']={'received':True,'text':'pass'}
                else:s['corporate_resolution']=[{'state':'accepted'}]
                with self.subTest(mode=mode):self.assertFalse(completed_payment_model_only(c,plan,s))

    def test_completed_payment_pass_can_only_ack_unchanged_money_and_exact_inactive_default(self):
        from finance_http import source
        from finance_native_stage import stage_contract
        self.execute();c=read_json(self.input)
        c.update(stage='payments',bound_procedures=True,payments=[{'mode':'bank_transfer','person_id':'S1','name':'One','amount':'4.00'},
            {'mode':'bank_transfer','person_id':'S2','name':'Two','amount':'6.00'}],payments_contract=stage_contract('payments'))
        adapter=self.folder/'native-stage-adapter.js';adapter.write_text(source('payments'))
        c['adapter_sha256']=digest(adapter);atomic_json(self.input,c)
        original={'19':[{'BX_AMT':'10.00','YT_AMT':'0.00','WT_AMT':'10.00','CLR_AMT':'0.00'}],
            '22':[{'SNO':'TEST001','SNAME':'Fixture','AMOUNT':'0.00'}],
            '994':[{'TRANSFER':'','ZR_PROJ':'','AMOUNT':'','PROJ_NAME':'','REMARK':''}]}
        original['24']=[{'BANKSNAME':'Invoice seller A','AMOUNT':'0.00'},{'BANKSNAME':'Invoice seller B','AMOUNT':'0.00'}]
        changes={'19':[dict(original['19'][0],YT_AMT='10.00',WT_AMT='0.00')],
            '22':[{'SNO':'S1','SNAME':'One','AMOUNT':'4.00'},{'SNO':'S2','SNAME':'Two','AMOUNT':'6.00'}]}
        plan={**self.prepare,'action':'payments-prepare','original':original,'changes':changes,
            'bank_bindings':[{'person_id':'S1'},{'person_id':'S2'}],'bank_check_flag':'F','card_bindings':[],
            'corporate_bindings':[],'definition_sha256':c['payments_contract']['definition_sha256']}
        atomic_json(self.folder/'native-stage-prepare.json',{'result':plan})
        pending=read_json(self.pending);pending['operation']='step:payments'
        pending['verification'].update(stage='payments',input_sha256=digest(self.input),prepare_sha256=digest(self.folder/'native-stage-prepare.json'))
        atomic_json(self.pending,pending)
        keys=['original','changes','definition_sha256','bank_bindings','bank_check_flag','card_bindings','corporate_bindings']
        config={**c,'expected_plan':{k:plan[k]for k in keys}}
        script=self.output.with_suffix('.js');script.write_text('(async()=>{\n'+adapter.read_text()+'\nreturn await reimbursementPaymentsSave('+json.dumps(config,ensure_ascii=False)+');\n})()')
        saved=read_json(self.output);saved.update(script=str(script),source_sha256=digest(script))
        saved['result']={**plan,'action':'payments-save','ok':True,'complete':True,'system_write':True,'save_dispatched':True,
            'state':'saved_independent_readback_required','save_response':{'received':True,'type':'string','text':'pass'},
            'requests':[{'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'}]}
        atomic_json(self.output,saved)
        observed=self.readback();observed['result'].update(domain='payments',sections=[
            {'funcno':no,'kind':'form','rows':copy.deepcopy(rows)}for no,rows in original.items()])
        observed['result']['sections'][1]['rows']=[{'SNO':'','SNAME':'','AMOUNT':''}]
        observed['result']['sections'][2]['rows']=[{'TRANSFER':'转其他费用','ZR_PROJ':'','AMOUNT':'0.00','PROJ_NAME':'','REMARK':'','READONLY':'T'}]
        observed['result']['sections'][3]['rows']=[{'BANKSNAME':'','AMOUNT':''}]
        with patch('finance_native_stage.validate_plan'):
            self.assertEqual(verify_ack(self.paths,pending,observed,'not_applied')['outcome'],'not_applied')
            for mode in ['unknown_response','positive_payment','changed_person','changed_serial','nonempty_project','changed_default','corporate_payment']:
                r,s=copy.deepcopy(observed),copy.deepcopy(saved)
                if mode=='unknown_response':s['result']['requests'][0]['status']='unknown'
                elif mode=='positive_payment':r['result']['sections'][1]['rows'][0]['AMOUNT']='1.00'
                elif mode=='changed_person':r['result']['sections'][1]['rows'][0]['SNO']='OTHER'
                elif mode=='changed_serial':r['result']['bill']['t.serial_no']='456'
                elif mode=='nonempty_project':r['result']['sections'][2]['rows'][0]['ZR_PROJ']='OTHER'
                elif mode=='changed_default':r['result']['sections'][2]['rows'][0]['READONLY']='F'
                else:r['result']['sections'][3]['rows'][0]['AMOUNT']='1.00'
                atomic_json(self.output,s)
                with self.subTest(mode=mode),self.assertRaises(ValueError):verify_ack(self.paths,pending,r,'not_applied')

    def test_accepted_payment_with_draft_initialization_requires_all_steps_and_replies(self):
        from finance_native_stage import completed_accepted_payments
        c={'stage':'payments','bound_procedures':True,'payments':[{'mode':'bank_transfer'}],'draft_context_contract':{'schema':'fixed'}}
        plan={'bank_check_flag':'F','card_bindings':[],'corporate_bindings':[]}
        save={**plan,'ok':True,'complete':True,'save_dispatched':True,'system_write':True,
              'state':'saved_independent_readback_required','save_response':{'received':True,'type':'string','text':'pass'},
              'draft_initialization':[{'procedure_index':0,'state':'accepted'},{'procedure_index':1,'state':'accepted'}],
              'requests':[{'endpoint':endpoint,'status':'received'}for endpoint in ['commonUpdate_responseButtonEvent.action','common_callProc.action','common_callProc.action','commonUpdate_responseButtonEvent.action']]}
        self.assertTrue(completed_accepted_payments(c,plan,save))
        for mode in ['unknown','unfinished','extra_button','missing_initialization','wrong_response']:
            bad=copy.deepcopy(save)
            if mode=='unknown':bad['requests'][1]['status']='unknown'
            elif mode=='unfinished':bad['draft_initialization'][1]['state']='dispatched'
            elif mode=='extra_button':bad['requests'].append({'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'})
            elif mode=='missing_initialization':bad['draft_initialization'].pop()
            else:bad['save_response']['text']='judge:confirm'
            with self.subTest(mode=mode):self.assertFalse(completed_accepted_payments(c,plan,bad))

    def test_initialized_payment_rejection_requires_completed_exact_model(self):
        from finance_native_stage import completed_initialized_payment_rejection
        raw='passlocal(0-model:synthetic)'
        contract={'before_load_procs':['fixed'],'before_load_empty_loan_reply_sha256':hashlib.sha256(raw.encode()).hexdigest()}
        c={'stage':'payments','payments_contract':{'before_load_procs':['fixed']},'payments':[{'mode':'bank_transfer'}]}
        plan={'bank_check_flag':'F','original':{},'changes':{},'bank_bindings':[],'definition_sha256':'fixed'}
        saved={'ok':False,'save_dispatched':True,'error':'NATIVE_PROTOCOL_RESPONSE_UNKNOWN','save_response':{'received':True,'text':'ERROR:待报销金额10已在其他页面被修改为5，请返回刷新页面@'},'prepared':plan,'payment_initialization':[{'procedure_index':0,'state':'accepted','response':raw}],'requests':[{'endpoint':'common_callProc.action','status':'received'},{'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'}]}
        with patch('finance_native_stage.stage_contract',return_value=contract):
            self.assertTrue(completed_initialized_payment_rejection(c,plan,saved))
            for mode in ['unknown','different_model','no_initialization','other_reply','new_bank_check']:
                s=copy.deepcopy(saved)
                if mode=='unknown':s['requests'][-1]['status']='unknown'
                elif mode=='different_model':s['payment_initialization'][0]['response']='other'
                elif mode=='no_initialization':s['payment_initialization']=[]
                elif mode=='other_reply':s['save_response']['text']='pass'
                else:s['requests'].insert(0,{'endpoint':'bankCheck_BankCheckDtl.action','status':'received'})
                with self.subTest(mode=mode):self.assertFalse(completed_initialized_payment_rejection(c,plan,s))

    def test_recover_historical_funding_only_reads_and_records_observed_outcome(self):
        from finance_native_create import ref

        self.execute()
        config = read_json(self.input)
        adapter = self.folder/'native-stage-adapter.js'
        adapter.write_text('// historical adapter fixture\n',encoding='utf-8')
        config.update(stage='funding',funding=[{'code':'F1'}],budget_allocation_mode='system_default_single_funding',
                      adapter_sha256=digest(adapter),funding_contract={'definition_sha256':'historic'},
                      contracts=[],budget_contracts=[])
        form = read_json(self.paths['form'])
        form['funding'] = [{'code':'F1','amount':'10.00'}]
        atomic_json(self.paths['form'],form)
        config['form_sha256'] = digest(self.paths['form'])
        atomic_json(self.input,config)
        old_bill = {'t.serial_no':'123','t.REQ_INFO':'TEST001-示例','t.status':'-99','t.lc_finish':'F',
                    't.total_amt':'10.00','t.uni_prj_code':''}
        expected = {'original':{'budget_rows':[]},'changes':{'projects':['F1']},
                    'definition_sha256':'historic','candidates':[{'code':'F1','external':True}]}
        plan = {**self.prepare,**expected,'action':'funding-prepare','bill':old_bill}
        prepare_path = self.folder/'native-stage-prepare.json'
        atomic_json(prepare_path,{'result':plan})
        pending = read_json(self.pending)
        pending['operation'] = 'step:funding'
        pending['verification'].update(stage='funding',form_sha256=config['form_sha256'],input_sha256=digest(self.input),prepare_sha256=digest(prepare_path))
        atomic_json(self.pending,pending)
        script = self.output.with_suffix('.js')
        script.write_text('(async()=>{\n'+adapter.read_text()+'\nreturn await reimbursementFundingSave('+
                          json.dumps({**config,'expected_plan':expected},ensure_ascii=False)+');\n})()')
        saved = read_json(self.output)
        names = ['initialize','select-other:F1','save']
        saved.update(script=str(script.resolve()),source_sha256=digest(script),tab_id=config['tab_id'],operation_kind='write',
                     no_replay=True,result_marker='reimbursement-result-'+'a'*32,
                     result={**plan,'action':'funding-save','state':'saved_independent_readback_required',
                             'save_dispatched':True,'system_write':True,
                             'steps':[{'name':name,'state':'accepted'} for name in names],
                             'responses':[{'name':name,'text':'pass'} for name in names],
                             'requests':[{'status':'received'}]})
        atomic_json(self.output,saved)

        def read_only(args):
            path = Path(args[args.index('--output')+1])
            code = Path(args[2]).read_text()
            self.assertIn(adapter.read_text(),code)
            self.assertNotIn('reimbursementFundingSave(',code)
            self.assertEqual(args[args.index('--operation-kind')+1],'read')
            funding = path.name == 'funding-readback.json'
            observed = self.readback()
            observed.update(operation_kind='read',tab_id=config['tab_id'])
            observed['result'].update(bill={**old_bill,'t.uni_prj_code':'F1'},
                                      domain='funding' if funding else 'categories',
                                      sections=[{'funcno':'242' if funding else '307','kind':'grid','complete':True,
                                                 'rows':[{'t.uni_prj_code':'F1','t.select_flag':'已选','t.bx_amt':'0'}] if funding else []}])
            atomic_json(path,observed)
            return SimpleNamespace(returncode=0)

        recovered_path = self.root/'recover'/'output.json'
        recovered_path.parent.mkdir()
        with patch('finance_http.source',side_effect=AssertionError('恢复不能装入新版适配器')), \
             patch('finance_native_stage.subprocess.run',side_effect=read_only) as runtime:
            self.assertEqual(run(self.input,recovered_path,recover=True),0)
        self.assertEqual(runtime.call_count,2)
        self.assertEqual(read_json(self.output),saved)
        recovered = read_json(recovered_path)
        self.assertEqual(verify_ack(self.paths,pending,recovered,'needs_correction')['selected_projects'],['F1'])
        with self.assertRaises(ValueError):
            verify_ack(self.paths,pending,recovered,'not_applied')
        funded_path = Path(recovered['funding_readback']['path'])
        funded = read_json(funded_path)
        funded['result']['sections'][0]['rows'][0]['t.bx_amt'] = '10.00'
        atomic_json(funded_path,funded)
        with self.assertRaises(ValueError):
            verify_ack(self.paths,pending,{**recovered,'funding_readback':ref(funded_path)},'needs_correction')
        funded['result']['sections'][0]['rows'] = []
        funded['result']['bill'] = old_bill
        atomic_json(funded_path,funded)
        recovered['funding_readback'] = ref(funded_path)
        recovered['result']['bill'] = old_bill
        self.assertEqual(verify_ack(self.paths,pending,recovered,'not_applied')['selected_projects'],[])
        with self.assertRaises(ValueError):
            verify_ack(self.paths,pending,recovered,'needs_correction')
        script.write_text(script.read_text()+'\n// modified after save')
        with self.assertRaisesRegex(ValueError,'源码或marker漂移'):
            verify_ack(self.paths,pending,recovered,'not_applied')
        self.assertTrue(self.pending.exists())

    def test_default_funding_known_pre_dispatch_rejection_requires_unchanged_complete_plan(self):
        self.execute();c=read_json(self.input);c['stage']='funding';atomic_json(self.input,c)
        plan=copy.deepcopy(self.prepare);plan.update(action='funding-prepare',original={'budget_rows':[],'implicit_default':{'synthetic':'same'}},changes={})
        atomic_json(self.folder/'native-stage-prepare.json',{'result':plan})
        pending=read_json(self.pending);pending['operation']='step:funding';v=pending['verification'];v.update(stage='funding',input_sha256=digest(self.input),prepare_sha256=digest(self.folder/'native-stage-prepare.json'))
        saved=read_json(self.output);saved['result'].update(action='funding-save',ok=False,system_write=False,save_dispatched=False,state='rejected_before_save',steps=[]);atomic_json(self.output,saved)
        observed=self.readback();observed['result']=plan
        with patch('finance_native_stage.validate_plan'):
            self.assertTrue(verify_ack(self.paths,pending,observed,'not_applied')['rejected_before_dispatch'])
            for mode in ['changed','dispatched','unknown']:
                bad=copy.deepcopy(observed);receipt=copy.deepcopy(saved)
                if mode=='changed':bad['result']['original']['implicit_default']['synthetic']='changed'
                if mode=='dispatched':receipt['result']['save_dispatched']=True
                if mode=='unknown':receipt['result']['state']='unknown_save_readback_required'
                atomic_json(self.output,receipt)
                with self.subTest(mode=mode),self.assertRaises(ValueError):verify_ack(self.paths,pending,bad,'not_applied')



    def test_payroll_default_funding_requires_exact_people_budget_period_and_binding(self):
        from finance_native_stage import verify_remuneration_default
        c={'system_mode':'remuneration','serial':'123','expected_amount':'10.00','funding':[{'code':'F1'}],'remuneration_native_source':{'sha256':'bound'},'activity':{'period_start':'2026-05-01','period_end':'2026-05-31','approved_people':{'S1':{'name':'合成人员','amount':'10.00'}}}}
        proof={'kind':'system_default_remuneration_funding','source_binding':c['remuneration_native_source'],'amounts':[],'bill':{'t.serial_no':'123','t.uni_prj_code':'F1','t.bx_type':'8'},'categories':[{'group':'学生-学生其他劳务','project':'F1','budget':'B1','amount':'10.00'}],'salary':{'original':{'dd.state_ybx':'学生人员一般薪酬','dd.state':'学生','dd.abst':'学生其他劳务','dd.ff_startdate':'2026-05-01','dd.ff_enddate':'2026-05-31','dd.hastax':'T'},'rows':[{'t.serial_no':'123','t.unino':'S1','t.name':'合成人员','t.AMT':'10.00'}],'preview_people':[{'id':'S1','name':'合成人员','amount':'1000'}]}}
        verify_remuneration_default(c,proof)
        for mode in ['source','project','amount','identity','serial','period','duplicate','preview']:
            bad=copy.deepcopy(proof)
            if mode=='source':bad['source_binding']={}
            if mode=='project':bad['categories'][0]['project']='F2'
            if mode=='amount':bad['categories'][0]['amount']='9.00'
            if mode=='identity':bad['salary']['rows'][0]['t.unino']='S2'
            if mode=='serial':bad['salary']['rows'][0]['t.serial_no']='124'
            if mode=='period':bad['salary']['original']['dd.ff_enddate']='2026-06-01'
            if mode=='duplicate':bad['salary']['rows']*=2
            if mode=='preview':bad['salary']['preview_people'][0]['amount']='900'
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_remuneration_default(c,bad)

class NewCorporateBindingTests(unittest.TestCase):
    def test_native_identity_must_match_frozen_company_account_and_branch(self):
        from finance_native_stage import verify_corporate_binding_plan
        binding={'row_index':0,'name':'Synthetic Company','account':'123456789012','bank_name':'123456789012/Synthetic Branch','resolve_required':True}
        plan={'corporate_bindings':[binding],'changes':{'24':[{'BANKSNAME':binding['name'],'BANKACNT':binding['account'],'BANKNAME':binding['bank_name'],'AMOUNT':'10.00','TAXPAYER_ORD':''}]}}
        proof={**binding,'state':'accepted','taxpayer_ord':'native-taxpayer'};save={'corporate_resolution':[proof]}
        target=verify_corporate_binding_plan(plan,save);self.assertEqual(target['changes']['24'][0]['TAXPAYER_ORD'],'native-taxpayer');self.assertEqual(plan['changes']['24'][0]['TAXPAYER_ORD'],'')
        import copy
        for key,value in [('state','dispatched'),('name','Other Company'),('account','999999999999'),('bank_name','Other Branch'),('row_index',1),('taxpayer_ord','')]:
            bad=copy.deepcopy(save);bad['corporate_resolution'][0][key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):verify_corporate_binding_plan(plan,bad)


class NewCardBindingTests(unittest.TestCase):
    def test_native_generated_order_is_accepted_only_for_exact_planned_transaction(self):
        from finance_native_stage import verify_card_binding_plan
        c={'stage':'payments','case_id':'fixture','serial':'123','expected_userid':'TEST001','payments_contract':{'definition_sha256':'fixed'},'payments':[{'mode':'corporate_card'}]}
        transaction={'t.seq_no':'exact-sequence','t.account':'1234567890123456'}
        original={'19':[{'BX_AMT':'10.00','YT_AMT':'0.00','WT_AMT':'10.00','CLR_AMT':'0'}],'22':[],'285':[]}
        before={'original':original,'card_bindings':[{'transaction':transaction,'selection_required':True,'selected_amount':'10.00'}]}
        after={'ok':True,'complete':True,'action':'payments-prepare','business_transport':'native_http','save_dispatched':False,
          'case_id':'fixture','serial':'123','expected_userid':'TEST001','definition_sha256':'fixed','bill':{'t.status':'-99','t.lc_finish':'F'},
          'original':{'19':[{'BX_AMT':'10.00','YT_AMT':'10.00','WT_AMT':'0.00','CLR_AMT':'0'}],'22':[],
            '285':[{'GWK_SEQ_NO':'exact-sequence','GWK_BANKACNT':'1234567890123456','GWK_ORD':'native-generated','AMOUNT':'10.00'}]},
          'changes':{},'card_bindings':[{'transaction':transaction}]}
        save={'card_selection':{'state':'accepted','transaction':transaction,'selected_amount':'10.00','post_binding_plan':after}}
        self.assertEqual(verify_card_binding_plan(c,before,save),after)
        import copy
        for mode in ['other_section','summary','account','amount','duplicate','unknown']:
            bad=copy.deepcopy(save);plan=bad['card_selection']['post_binding_plan']
            if mode=='other_section':plan['original']['22']=[{'AMOUNT':'1.00'}]
            if mode=='summary':plan['original']['19'][0]['BX_AMT']='11.00'
            if mode=='account':plan['original']['285'][0]['GWK_BANKACNT']='9999999999'
            if mode=='amount':plan['original']['285'][0]['AMOUNT']='9.00'
            if mode=='duplicate':plan['original']['285'].append(plan['original']['285'][0])
            if mode=='unknown':bad['card_selection']['state']='dispatched'
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_card_binding_plan(c,before,bad)



if __name__=='__main__':unittest.main()
