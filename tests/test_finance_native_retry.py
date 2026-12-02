"""HTTP清理沿原preview/confirm/readback/pending闭环；全部使用合成资料。"""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from assistant_api import AssistantService,read_json,atomic_json
import finance_invoice_retry as retry
from finance_native_retry import confirm_evidence,verify_ack,SCHEMA,native_plan_request
from reimburse import acknowledge,begin_write

class NativeRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.service=AssistantService(self.root,[self.root]);self.service.new_case('retry_fixture')
        self.bundle,self.paths=self.service.resolve('retry_fixture')
        source=self.root/'original.pdf';source.write_bytes(b'%PDF-synthetic-single-invoice');sha=retry.sha(source)
        self.row={'t.filesequcode':'a'*32,'t.show_filename':sha+'.pdf','t.show_err_msg':'无法识别图像'}
        self.protected={'t.filesequcode':'b'*32,'t.show_filename':'2'*64+'.pdf','t.show_err_msg':'其他票错误'}
        self.manifest={'case_id':'retry_fixture','expected_userid':'TEST001','original_files':[{'path':str(source),'sha256':sha,'invoice_number_candidates':['99000000000000001234']}]}
        self.request={'case_id':'retry_fixture','tab_id':'99','expected_userid':'TEST001','grid':'113','action':'cleanup',
                      'targets':[{'invoice_number':'99000000000000001234','source_sha256':sha,'filecode':'a'*32}]}
        self.button=read_json(Path(retry.ROOT)/'data/finance_retry_contract.json')['grids']['113']['cleanup_button']
        self.pool=self.capture('53',[],'12:00:00')
        self.recognition=self.capture('113',[self.row,self.protected],'12:00:00')
        self.inspection=self.inspect('12:00:00')
        plan=retry.preview(self.request,self.manifest,self.pool,self.recognition,self.inspection)
        inputs={}
        for name,value in [('request',self.request),('manifest',self.manifest),('pool',self.pool),('recognition',self.recognition),('inspection',self.inspection)]:
            path=self.root/(name+'.json');atomic_json(path,value);inputs[name]={'path':str(path),'sha256':retry.sha(path)}
        self.plan={**plan,'inputs_evidence':inputs};self.plan_path=self.root/'plan.json';atomic_json(self.plan_path,self.plan)
    def capture(self,grid,rows,time):
        return {'schema':'ustc-edge-operation-v2','phase':'script_completed','tab_id':'99','result':{
            'ok':True,'projid':'WF_YBX','identity':{'userid':'TEST001'},'business_transport':'native_http','mode':'native_http_full_grid',
            'complete':True,'scopeComplete':True,'page_context_modified':False,'observed_at':'2026-10-29T'+time+'Z',
            'grids':[{'funcno':grid,'rows':copy.deepcopy(rows),'records':len(rows),'rowCount':len(rows),'loading':False,'complete':True,'allRecordsVisible':False}]}}
    def inspect(self,time):
        return {'phase':'script_completed','tab_id':'99','result':{'ok':True,'schema':'ustc-finance-invoice-retry-inspect-v1',
            'business_transport':'native_http','identity':{'userid':'TEST001'},'projid':'WF_YBX','observed_at':'2026-10-29T'+time+'Z',
            'definitionCaptureComplete':True,'grid':copy.deepcopy(self.recognition['result']['grids'][0]),'buttonDefinitions':[self.button]}}
    def action(self,action='confirm',time='12:01:00'):
        return {'schema':'ustc-edge-operation-v2','phase':'script_completed','tab_id':'99','executed_at_utc':'2026-10-29T'+time+'Z',
            'result':{'ok':True,'case_id':'retry_fixture','business_transport':'native_http','request_id':'fixed_request','action':action,
                'server_accepted':True,'server_status':'pass',
                'marker':{'plan_digest':retry.digest(self.plan),'phase':'confirm_http_received' if action=='confirm'else'awaiting_http_confirmation'}}}
    def test_native_preview_has_no_fabricated_selection_and_rebuilds_all_evidence(self):
        self.assertTrue(self.plan['ready']);self.assertEqual(self.plan['business_transport'],'native_http')
        self.assertIsNone(self.plan['before_selected_row_ids']);retry.verify_plan_evidence(self.plan)
        script=retry.action_script(self.plan,'fixed_request')
        self.assertIn('reimbursementRetryApi',script);self.assertNotIn('.click()',script)
    def test_confirmation_needs_new_http_inspection_and_unchanged_target(self):
        arm=self.action('cleanup');fresh=self.inspect('12:01:01');self.assertTrue(confirm_evidence(self.plan,arm,fresh))
        with self.assertRaises(ValueError):confirm_evidence(self.plan,arm,self.inspection)
        fresh['result']['grid']['rows'][0]['t.show_err_msg']='different'
        with self.assertRaises(ValueError):confirm_evidence(self.plan,arm,fresh)
    def saved_readback(self,protected=True):
        folder=self.paths['state'].parent/'receipts'/'confirm';folder.mkdir(parents=True)
        native=self.action();script=folder/'native.js';script.write_text(retry.action_script(self.plan,'fixed_request',True),encoding='utf-8',newline='\n')
        native.update(script=str(script),source_sha256=retry.sha(script));nativepath=folder/'native.json';atomic_json(nativepath,native)
        pool=self.capture('53',[],'12:02:00');rec=self.capture('113',[self.protected]if protected else[],'12:02:00')
        result=retry.readback(self.plan,pool,rec,native)
        refs={}
        for name,value in [('pool',pool),('recognition',rec)]:
            p=self.root/('after-'+name+'.json');atomic_json(p,value);refs[name]={'path':str(p),'sha256':retry.sha(p)}
        result['inputs_evidence']={'plan':{'path':str(self.plan_path),'sha256':retry.sha(self.plan_path)},'receipt':{'path':str(nativepath),'sha256':retry.sha(nativepath)},**refs}
        output=self.root/'verified.json';atomic_json(output,result)
        pending={'case_id':'retry_fixture','serial':None,'operation':'invoice:http-cleanup','output_directory':str(folder),
                 'started_at_utc':'2026-10-29T12:00:30Z','verification':{'schema':SCHEMA,'plan':str(self.plan_path),'plan_sha256':retry.sha(self.plan_path)}}
        atomic_json(self.paths['state'].parent/'pending_write.json',pending)
        return pending,output
    def test_independent_inventory_and_original_confirm_unlock_original_pending(self):
        pending,out=self.saved_readback();proof=verify_ack(pending,out);self.assertTrue(proof['native_cleanup_verified'])
        result=acknowledge(self.paths,out,'目标记录消失，其他记录保留','saved')
        self.assertTrue(result['pending_cleared']);self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())
    def test_missing_protected_record_cannot_unlock_or_begin_another_write(self):
        pending,out=self.saved_readback(False)
        with self.assertRaises(ValueError):verify_ack(pending,out)
        with self.assertRaises(ValueError):acknowledge(self.paths,out,'不能解锁','saved')
        with self.assertRaises(ValueError):begin_write(self.paths,read_json(self.paths['form']),'step:basic',self.root)
        self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())
    def test_unknown_or_wrong_original_action_cannot_be_readback_success(self):
        for phase in ['unknown','not_dispatched']:
            receipt=self.action();receipt['phase']=phase
            with self.assertRaises(ValueError):retry.readback(self.plan,self.capture('53',[],'12:02:00'),self.capture('113',[self.protected],'12:02:00'),receipt)
    def test_legacy_plan_cannot_pass_native_dispatch_gate(self):
        req={'case_id':'retry_fixture','parameters':{'action':'confirm'},'workspace':str(self.root),'material_roots':[str(self.root)]}
        with patch.object(AssistantService,'_typed_case_artifact',return_value=(None,self.plan,None)):
            self.assertTrue(native_plan_request(req))
        with patch.object(AssistantService,'_typed_case_artifact',return_value=(None,{'ready':True},None)):
            self.assertFalse(native_plan_request(req))

    def test_confirm_persists_original_pending_before_http_and_cannot_repeat(self):
        arm=self.root/'arm.json';fresh=self.root/'new-inspection.json'
        atomic_json(arm,self.action('cleanup'));atomic_json(fresh,self.inspect('12:01:01'))
        calls=[]
        def runtime(source,request,output,kind):
            pending=read_json(self.paths['state'].parent/'pending_write.json')
            self.assertEqual(pending['operation'],'invoice:http-cleanup');self.assertEqual(pending['verification']['schema'],SCHEMA)
            self.assertEqual(kind,'write');calls.append(source)
            return self.action()
        def argv(output,request_id):
            return ['retry','confirm','--plan',str(self.plan_path),'--plan-sha256',retry.sha(self.plan_path),
                '--receipt',str(arm),'--receipt-sha256',retry.sha(arm),'--inspection',str(fresh),
                '--request-id',request_id,'--bundle',str(self.bundle),'--execute','--output',str(output)]
        first=self.root/'confirm'/'output.json';first.parent.mkdir()
        with patch.object(retry,'ROOT',self.root),patch.object(retry,'run_browser',side_effect=runtime):
            with patch.object(sys,'argv',argv(first,'first_request')):self.assertEqual(retry.main(),0)
            with patch.object(sys,'argv',argv(self.root/'second.json','different_request')):
                with self.assertRaises(ValueError):retry.main()
        self.assertEqual(len(calls),1)

    def test_unknown_recovery_reads_only_original_marker_and_preserves_old_receipt(self):
        from finance_native_retry import recover_original
        from registered_page_owner import RegisteredPageOwner
        folder=self.root/'original';folder.mkdir();script=folder/'native.js'
        script.write_text(retry.action_script(self.plan,'fixed_request',True),encoding='utf-8',newline='\n');receipt=folder/'native.json'
        old={'schema':'ustc-edge-operation-v2','phase':'unknown','tab_id':'99','script':str(script),
             'source_sha256':retry.sha(script),'result_marker':'reimbursement-result-'+'d'*32}
        atomic_json(receipt,old);original_bytes=receipt.read_bytes()
        with patch.object(RegisteredPageOwner,'before_child_dispatch'),patch('finance_backend.assert_original_transport'),patch('edge_runtime.read_marker',return_value=self.action()['result'])as marker:
            recovered=recover_original(self.plan,'fixed_request','confirm',receipt,retry.sha(receipt))
        marker.assert_called_once_with(old['result_marker'],'99',timeout=45)
        self.assertFalse(recovered['original_marker_recovery']['script_reexecuted'])
        self.assertEqual(receipt.read_bytes(),original_bytes)
        changed={**old,'phase':'not_dispatched'};atomic_json(receipt,changed)
        with patch('edge_runtime.read_marker')as marker:
            with self.assertRaises(ValueError):recover_original(self.plan,'fixed_request','confirm',receipt,retry.sha(receipt))
        marker.assert_not_called()

    def test_explicit_server_rejection_requires_unchanged_targets_before_not_applied(self):
        pending,out=self.saved_readback()
        data=read_json(out);refs=data['inputs_evidence'];native=read_json(refs['receipt']['path'])
        native['result'].update(server_accepted=False,server_status='error')
        native['result']['marker']['phase']='confirm_http_rejected'
        atomic_json(refs['receipt']['path'],native)
        rec=self.capture('113',[self.row,self.protected],'12:02:00');atomic_json(refs['recognition']['path'],rec)
        result=retry.readback(self.plan,read_json(refs['pool']['path']),rec,native)
        for ref in refs.values():ref['sha256']=retry.sha(ref['path'])
        atomic_json(out,{**result,'inputs_evidence':refs})
        self.assertTrue(verify_ack(pending,out,'not_applied')['native_cleanup_verified'])
        with self.assertRaises(ValueError):verify_ack(pending,out,'saved')
        self.assertTrue(acknowledge(self.paths,out,'明确拒绝，目标及非目标记录仍在','not_applied')['pending_cleared'])

    def as_reidentify(self):
        self.request['action']='reidentify'
        self.button=read_json(Path(retry.ROOT)/'data/finance_retry_contract.json')['grids']['113']['reidentify_button']
        self.inspection['result']['buttonDefinitions']=[self.button]
        self.inspection['result']['native_ocr_contract_verified']=True
        plan=retry.preview(self.request,self.manifest,self.pool,self.recognition,self.inspection)
        self.assertTrue(plan['ready'])
        refs=copy.deepcopy(self.plan['inputs_evidence'])
        for name,value in [('request',self.request),('inspection',self.inspection)]:
            atomic_json(refs[name]['path'],value);refs[name]['sha256']=retry.sha(refs[name]['path'])
        self.plan={**plan,'inputs_evidence':refs};atomic_json(self.plan_path,self.plan)

    def reidentify_readback(self,pool,recognition):
        pending,out=self.saved_readback()
        pending['operation']='invoice:http-reidentify'
        from finance_native_retry import REIDENTIFY_SCHEMA
        pending['verification']['schema']=REIDENTIFY_SCHEMA
        atomic_json(self.paths['state'].parent/'pending_write.json',pending)
        refs=read_json(out)['inputs_evidence'];native=read_json(refs['receipt']['path'])
        native['result'].update(server_status='success',ocr_status='pass' if pool else 'fail')
        atomic_json(refs['receipt']['path'],native)
        for name,value in [('pool',self.capture('53',pool,'12:02:00')),('recognition',self.capture('113',recognition,'12:02:00'))]:
            atomic_json(refs[name]['path'],value)
        result=retry.readback(self.plan,read_json(refs['pool']['path']),read_json(refs['recognition']['path']),native)
        for ref in refs.values():ref['sha256']=retry.sha(ref['path'])
        atomic_json(out,{**result,'inputs_evidence':refs});return pending,out

    def test_reidentify_needs_unique_normal_authenticated_pool_after_original_ocr(self):
        self.as_reidentify()
        row={'t.tk_guid':'c'*32,'t.tk_code_abst':'普/全电票/99000000000000001234',
             't.tk_mod_flag':'NORMAL','t.auth_rst_desc':'正常(已认证)'}
        pending,out=self.reidentify_readback([row],[self.protected])
        result=verify_ack(pending,out,'saved');self.assertTrue(result['native_reidentify_verified'])
        self.assertFalse(result['claim_created']);self.assertFalse(result['buyer_fields_verified'])
        self.assertTrue(acknowledge(self.paths,out,'原OCR后完整回读正常认证，未建单','saved')['pending_cleared'])

    def test_reidentify_error_is_needs_correction_and_processing_cannot_unlock(self):
        self.as_reidentify();pending,out=self.reidentify_readback([],[self.row,self.protected])
        self.assertTrue(verify_ack(pending,out,'needs_correction')['native_reidentify_verified'])
        with self.assertRaises(ValueError):verify_ack(pending,out,'saved')
        refs=read_json(out)['inputs_evidence'];rec=read_json(refs['recognition']['path'])
        rec['result']['grids'][0]['rows'][0]['t.show_err_msg']=''
        atomic_json(refs['recognition']['path'],rec)
        native=read_json(refs['receipt']['path']);result=retry.readback(self.plan,read_json(refs['pool']['path']),rec,native)
        refs['recognition']['sha256']=retry.sha(refs['recognition']['path']);atomic_json(out,{**result,'inputs_evidence':refs})
        with self.assertRaises(ValueError):verify_ack(pending,out,'needs_correction')

    def upload_binding(self):
        from finance_native_upload import SCHEMA as upload_schema,acknowledged_error_bindings
        source=self.manifest['original_files'][0]
        folder=self.paths['state'].parent/'receipts'/'upload';folder.mkdir(parents=True)
        batch={'caseId':'retry_fixture','expectedUserid':'TEST001'}
        c={'schema':upload_schema,'case_id':'retry_fixture','expected_userid':'TEST001','batch':batch,
           'sources':[{'name':'original.pdf','path':source['path'],'sha256':source['sha256'],
                       'invoice_numbers':['99000000000000001234']}]}
        input_path=folder/'native-upload-input.json';atomic_json(input_path,c)
        ack={'case_id':'retry_fixture','operation':'invoice:http-upload','outcome':'needs_correction','status':'operator_readback_recorded',
             'verification':{'schema':upload_schema,'input':str(input_path),'input_sha256':retry.sha(input_path)},
             'upload_reconciliation':{'schema':upload_schema,'batch':batch,'independent_http_readback':True,'accounted_files':[
                 {'state':'recognition_error','name':'original.pdf','sha256':source['sha256'],'filecode':'a'*32}]}}
        ack_path=folder/'operator_readback_ack.json';atomic_json(ack_path,ack)
        state=read_json(self.paths['state']);state['native_upload_acknowledgements']=[{'path':str(ack_path),'sha256':retry.sha(ack_path)}]
        atomic_json(self.paths['state'],state)
        return acknowledged_error_bindings(self.service,'retry_fixture','TEST001')[0]

    def test_original_filename_is_bound_by_original_upload_ack_not_filename_guess(self):
        binding=self.upload_binding();self.manifest['native_upload_bindings']=[binding]
        self.row['t.show_filename']='original.pdf'
        self.recognition['result']['grids'][0]['rows'][0]=copy.deepcopy(self.row)
        self.inspection['result']['grid']['rows'][0]=copy.deepcopy(self.row)
        plan=retry.preview(self.request,self.manifest,self.pool,self.recognition,self.inspection)
        self.assertTrue(plan['ready']);self.assertEqual(plan['targets'][0]['native_filename'],'original.pdf')
        self.assertEqual(plan['targets'][0]['native_upload_binding']['source_sha256'],self.manifest['original_files'][0]['sha256'])
        self.manifest.pop('native_upload_bindings')
        with self.assertRaises(ValueError):retry.preview(self.request,self.manifest,self.pool,self.recognition,self.inspection)

    def test_upload_error_binding_rejects_actor_and_changed_certificate(self):
        from finance_native_upload import validate_error_binding
        binding=self.upload_binding()
        with self.assertRaises(ValueError):validate_error_binding(binding,'retry_fixture','OTHER')
        path=Path(binding['acknowledgement']['path']);path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaises(ValueError):validate_error_binding(binding,'retry_fixture','TEST001')


class NativeReleaseTests(unittest.TestCase):
    capture = NativeRetryTests.capture
    inspect = NativeRetryTests.inspect
    action = NativeRetryTests.action

    def setUp(self):
        from datetime import datetime, timedelta, timezone

        NativeRetryTests.setUp(self)
        self.now = datetime.now(timezone.utc)
        source = self.manifest['original_files'][0]
        source['total_amount'] = '124.60'
        self.target = {'invoice_number': source['invoice_number_candidates'][0],
                       'source_sha256': source['sha256'], 'native_guid': 'c'*32}
        self.request.update(grid='53', action='release', targets=[self.target])
        self.invoice = {'t.tk_guid': self.target['native_guid'], 't.tk_no': self.target['invoice_number'],
                        't.tk_total_amt': '124.60', 't.tk_mod_flag': 'NORMAL',
                        't.auth_rst_desc': '正常(已认证)', 't.serial_no': '', 't.PC_Has_chosen': 'N'}
        self.other = {**self.invoice, 't.tk_no': '9'*20, 't.tk_guid': 'd'*32}
        self.rec_row = {**self.row, 't.tk_filecode': 'e'*32}
        self.authorization = {'case_id': 'retry_fixture', 'expected_userid': 'TEST001',
                              'destination': {'case_id': 'other_case', 'userid': 'TEST002'},
                              'reason': 'cross_account_transfer', 'owner_quote': '合成授权原话',
                              'source_ref': '合成授权出处', 'authorized_at': (self.now-timedelta(hours=1)).isoformat(),
                              'expires_at': (self.now+timedelta(hours=1)).isoformat(),
                              'invoices': [{k: self.target[k] for k in ('invoice_number', 'source_sha256')} | {'amount': '124.60'}]}
        self.auth_path = self.paths['case'].parent/'pool-release.json'
        self.register()

    def register(self):
        atomic_json(self.auth_path, self.authorization)
        self.request['pool_release_authorization'] = {'path': str(self.auth_path), 'sha256': retry.sha(self.auth_path)}
        case = read_json(self.paths['case'])
        case.setdefault('material_context', {})['pool_release_authorization'] = {
            'path': self.auth_path.name, 'sha256': retry.sha(self.auth_path)}
        atomic_json(self.paths['case'], case)

    def inventory(self, time='12:00:00', removed=False):
        pool = self.capture('53', [self.other] if removed else [self.invoice, self.other], time)
        recognition = self.capture('113', [self.rec_row], time)
        page = {'clear': True, 'selected_guids': []}
        for receipt in (pool, recognition):
            receipt['result']['release_page'] = copy.deepcopy(page)
        return pool, recognition

    def inspect_release(self, pool, recognition):
        definition = read_json(retry.ROOT/'data/finance_retry_contract.json')['grids']['53']
        body = copy.deepcopy(pool['result'])
        body.update(mode='native_http_invoice_retry_inspect', schema='ustc-finance-invoice-retry-inspect-v1',
                    grid=body['grids'][0], definitionCaptureComplete=True,
                    definition_sha256=definition['definition_sha256'], buttonDefinitions=[definition['cleanup_button']])
        body['grids'].extend(copy.deepcopy(recognition['result']['grids']))
        return {'phase': 'script_completed', 'tab_id': '99', 'result': body}

    def release_plan(self, *, inspection_change=None, freeze=False):
        pool, recognition = self.inventory()
        inspection = self.inspect_release(pool, recognition)
        if inspection_change:
            inspection_change(inspection['result'])
        plan = retry.preview(self.request, self.manifest, pool, recognition, inspection)
        if freeze:
            refs = {}
            for key, value in [('request', self.request), ('manifest', self.manifest), ('pool', pool),
                               ('recognition', recognition), ('inspection', inspection)]:
                path = self.root/(key+'.json')
                atomic_json(path, value)
                refs[key] = {'path': str(path), 'sha256': retry.sha(path)}
            self.plan = {**plan, 'inputs_evidence': refs}
            atomic_json(self.plan_path, self.plan)
        return plan

    def test_release_ready_and_cleanup_still_protects_normal_row(self):
        plan = self.release_plan(freeze=True)
        self.assertTrue(plan['ready'],plan.get('readiness_reasons'))
        retry.verify_plan_evidence(self.plan)
        pool, recognition = self.inventory()
        with self.assertRaisesRegex(ValueError, '正常.*不得清理'):
            retry.preview({**self.request, 'action': 'cleanup'}, self.manifest, pool, recognition,
                          self.inspect_release(pool, recognition))

    def test_rejects_bound_selected_wrong_amount_abnormal_and_unauthenticated(self):
        for field, value in [('serial_no', '261234567'), ('PC_Has_chosen', 'Y'),
                             ('tk_total_amt', '124.61'), ('tk_mod_flag', 'ERROR'), ('auth_rst_desc', '未认证')]:
            with self.subTest(field=field):
                key = 't.'+field
                before = self.invoice[key]
                self.invoice[key] = value
                self.assertFalse(self.release_plan()['ready'])
                self.invoice[key] = before

    def test_rejects_authorization_scope_expiry_actor_source_amount_and_missing_registration(self):
        from datetime import timedelta
        before = copy.deepcopy(self.authorization)
        changes = [
            {'invoices': [{**before['invoices'][0], 'invoice_number': '1'*20}]},
            {'expires_at': (self.now-timedelta(minutes=1)).isoformat()},
            {'expected_userid': 'TEST002'},
            {'destination': {'case_id': 'other_case', 'userid': 'test001'}},
            {'invoices': [{**before['invoices'][0], 'source_sha256': '0'*64}]},
            {'invoices': [{**before['invoices'][0], 'amount': '124.59'}]},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.authorization = {**before, **change}
                self.register()
                self.assertFalse(self.release_plan()['ready'])
        self.authorization = before
        self.register()
        self.request['pool_release_authorization']['sha256'] = '0'*64
        self.assertFalse(self.release_plan()['ready'])
        del self.request['pool_release_authorization']
        self.assertFalse(self.release_plan()['ready'])

    def test_rejects_over_twenty_page_drift_dialog_context_or_foreign_selection(self):
        self.request['targets'] = [self.target]*21
        self.assertFalse(self.release_plan()['ready'])
        self.request['targets'] = [self.target]
        for update in [lambda body: body['grid']['rows'][0].update({'t.PC_Has_chosen':'Y'}),
                       lambda body: body['release_page'].update(clear=False),
                       lambda body: body['release_page'].update(selected_guids=['a'*32])]:
            self.assertFalse(self.release_plan(inspection_change=update)['ready'])

    def release_receipt(self, action='confirm', time='12:01:00'):
        receipt = self.action(action, time)
        receipt['result']['marker']['action'] = 'release'
        return receipt

    def test_readback_checks_target_number_both_inventories_and_page_state(self):
        self.assertTrue(self.release_plan(freeze=True)['ready'])
        receipt = self.release_receipt()
        pool, rec = self.inventory('12:02:00', removed=True)
        report = retry.readback(self.plan, pool, rec, receipt)
        self.assertTrue(report['all_target_records_absent'])
        self.assertTrue(report['protected_records_unchanged'])
        pool['result']['grids'][0]['rows'][0]['t.tk_total_amt'] = '1.00'
        self.assertFalse(retry.readback(self.plan, pool, rec, receipt)['protected_records_unchanged'])
        pool, rec = self.inventory('12:02:00', removed=True)
        rec['result']['grids'][0]['rows'][0]['t.tk_no'] = self.target['invoice_number']
        self.assertFalse(retry.readback(self.plan, pool, rec, receipt)['protected_records_unchanged'])
        rec['result']['release_page']['clear'] = False
        with self.assertRaises(ValueError):
            retry.readback(self.plan, pool, rec, receipt)

    def test_release_ack_uses_original_confirm_and_preserves_claim_hold(self):
        from finance_native_retry import RELEASE_SCHEMA
        case = read_json(self.paths['case'])
        case['decisions'] = [{'status': 'held_by_user', 'scope': 'whole_claim'}]
        atomic_json(self.paths['case'], case)
        self.assertTrue(self.release_plan(freeze=True)['ready'])
        folder = self.paths['state'].parent/'receipts'/'release-confirm'
        folder.mkdir(parents=True)
        script = folder/'native.js'
        script.write_text(retry.action_script(self.plan, 'fixed_request', True), encoding='utf-8')
        receipt = self.release_receipt()
        receipt.update(script=str(script), source_sha256=retry.sha(script))
        native = folder/'output.json'
        atomic_json(native, receipt)
        pool, rec = self.inventory('12:02:00', removed=True)
        readback = retry.readback(self.plan, pool, rec, receipt)
        files = {'plan': self.plan_path, 'receipt': native}
        for key, value in [('pool', pool), ('recognition', rec)]:
            files[key] = folder/(key+'.json')
            atomic_json(files[key], value)
        readback['inputs_evidence'] = {key: {'path': str(path), 'sha256': retry.sha(path)} for key, path in files.items()}
        proof = folder/'readback.json'
        atomic_json(proof, readback)
        pending = {'case_id': 'retry_fixture', 'serial': None, 'operation': 'invoice:http-release',
                   'output_directory': str(folder), 'started_at_utc': '2026-10-29T12:00:30Z',
                   'verification': {'schema': RELEASE_SCHEMA, 'plan': str(self.plan_path), 'plan_sha256': retry.sha(self.plan_path)}}
        atomic_json(self.paths['state'].parent/'pending_write.json', pending)
        saved = acknowledge(self.paths, proof, '两表完整回读', 'saved')
        self.assertTrue(saved['native_release_verified'])
        self.assertTrue(saved['pending_cleared'])
        self.assertFalse(saved['native_cleanup_verified'])
        self.assertEqual(read_json(self.paths['case'])['decisions'], case['decisions'])

    def test_unknown_confirm_blocks_new_request_and_only_original_marker_can_recover(self):
        self.assertTrue(self.release_plan(freeze=True)['ready'])
        arm, fresh = self.root/'release-arm.json', self.root/'release-new-inspection.json'
        atomic_json(arm, self.release_receipt('release'))
        pool, rec = self.inventory('12:01:01')
        atomic_json(fresh, self.inspect_release(pool, rec))
        calls = []
        def runtime(source, request, output, kind):
            pending = read_json(self.paths['state'].parent/'pending_write.json')
            self.assertEqual(pending['operation'], 'invoice:http-release')
            self.assertEqual(kind, 'write')
            calls.append(source)
            return {**self.release_receipt(), 'phase':'unknown', 'result':{'ok':False}}
        def argv(request_id):
            return ['retry','confirm','--plan',str(self.plan_path),'--plan-sha256',retry.sha(self.plan_path),
                    '--receipt',str(arm),'--receipt-sha256',retry.sha(arm),'--inspection',str(fresh),
                    '--request-id',request_id,'--bundle',str(self.bundle),'--execute',
                    '--output',str(self.root/request_id/'output.json')]
        with patch.object(retry,'run_browser',side_effect=runtime), patch.object(retry,'foreground_sample',return_value={'hwnd':1,'pid':2}):
            with patch.object(sys,'argv',argv('first')):
                self.assertEqual(retry.main(),1)
            with patch.object(sys,'argv',argv('second')):
                with self.assertRaisesRegex(ValueError, '持久意图'):
                    retry.main()
        self.assertEqual(len(calls),1)
        self.assertEqual(read_json(self.root/'first'/'output.json')['foreground']['unchanged'],True)
