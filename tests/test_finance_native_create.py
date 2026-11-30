"""建单写入均使用合成票据/传输；验证真实接口的生命周期，不创建测试财务单。"""
import copy
import json
from pathlib import Path
import sys
import tempfile
from contextlib import nullcontext
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
import test_finance_native_selection as selected_fixture
import finance_native_create as native
import finance_native_selection as selection
import invoice_selection as old
from assistant_api import read_json,atomic_json


# 选项默认值使用合成配置，不读取维护者本机的专项选项。
_option_profiles = patch('finance_options.PROFILES', Path(__file__).resolve().parent/'fixtures/synthetic_option_profiles.json')


def setUpModule():
    _option_profiles.start()


def tearDownModule():
    _option_profiles.stop()


class ExistingDraftBindingTests(unittest.TestCase):
    def setUp(self):
        from assistant_api import AssistantService
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        service=AssistantService(self.root,[self.root]);service.new_case('existing_fixture')
        _,self.paths=service.resolve('existing_fixture');form=read_json(self.paths['form']);form['amount']='10.00';atomic_json(self.paths['form'],form)
        original=self.root/'invoice.pdf';original.write_bytes(b'synthetic invoice')
        self.number='12345678901234567890';self.original=original
        manifest=read_json(self.paths['invoices']);manifest.update(expected_count=1,original_files=[{'path':str(original),'sha256':native.sha(original),'invoice_number_candidates':[self.number]}]);atomic_json(self.paths['invoices'],manifest)
        self.folder=self.root/'.local/assistant_jobs/existing_fixture'/('j_'+'a'*24);self.folder.mkdir(parents=True)
        source=self.folder.parent/('j_'+'b'*24)/'output.json';source.parent.mkdir()
        self.bill={'t.serial_no':'123','t.REQ_INFO':'TEST001-Synthetic','t.total_amt':'10.00','t.status':'-99','t.lc_finish':'F','t.bx_type':'1'}
        atomic_json(source,{'phase':'script_completed','result':{'ok':True,'complete':True,'action':'bills-list','account_scope':'current_applicant','expected_userid':'TEST001','case_id':'existing_fixture','system_write':False,'total_records':1,'rows':[self.bill]}})
        params={'action':'reference-bill-read','domain':'used_invoices','reference_serial':'123','expected_userid':'TEST001','tab_id':'7','source_job_id':source.parent.name}
        atomic_json(self.folder/'request.json',{'case_id':'existing_fixture','operation':'business','execute':False,'parameters':params})
        script=self.folder/'business-api.js';script.write_text('synthetic fixed reader')
        self.receipt=self.folder/'output.json';self.value={'phase':'script_completed','operation_kind':'read','script':str(script),'source_sha256':native.sha(script),'tab_id':'7','result':{'ok':True,'complete':True,'reference_only':True,'business_transport':'native_http','system_write':False,'page_context_modified':False,'action':'bill-read','domain':'used_invoices','case_id':'existing_fixture','serial':'123','expected_userid':'TEST001','reference_source':{'job_id':source.parent.name,**native.ref(source)},'bill':self.bill,'sections':[{'funcno':'533','complete':True,'rows':[{'t.tk_guid':'c'*32,'t.tk_code_abst':'普/全电票/'+self.number,'t.serial_no':'123','t.tk_total_amt':'10.00'}]}]}}
        atomic_json(self.receipt,self.value)
        from invoice_audit import USTC
        self.audit={'path':str(original),'sha256':native.sha(original),'pages':[{'issues':[],'buyer_title':USTC['title'],'buyer_tax_id':USTC['tax_id'],'invoice_number_candidates':[self.number],'total_amount':'10.00'}]}

    def bind(self):
        with patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}),patch('invoice_audit.read_invoice',return_value=self.audit):
            return native.bind_existing(self.paths,self.receipt,'123')

    def test_exact_existing_draft_binds_without_creation_and_can_resume(self):
        value=self.bind();self.assertTrue(value['ok']);self.assertTrue(value['existing_draft']);self.assertFalse(value['creation_requested']);self.assertFalse(value['system_write'])
        self.assertEqual(read_json(self.paths['form'])['serial'],'123')
        self.assertEqual(read_json(self.paths['invoices'])['selected_invoices'][0]['number'],self.number)
        self.assertFalse(read_json(self.paths['invoices']).get('draft_creation_requested',False))
        self.assertTrue(self.bind()['ok'])

    def test_unknown_pending_other_account_and_wrong_invoice_rejected(self):
        before=self.paths['form'].read_bytes();pending=self.paths['state'].parent/'pending_write.json';atomic_json(pending,{'operation':'step:payments'})
        with self.assertRaises(ValueError):self.bind()
        pending.unlink()  # Only this test's synthetic marker.
        for change in ['account','number','amount','incomplete','serial']:
            value=copy.deepcopy(self.value);r=value['result']
            if change=='account':r['expected_userid']='OTHER001'
            elif change=='number':r['sections'][0]['rows'][0]['t.tk_code_abst']='普/全电票/'+'9'*20
            elif change=='amount':r['sections'][0]['rows'][0]['t.tk_total_amt']='11.00'
            elif change=='incomplete':r['sections'][0]['complete']=False
            else:r['serial']='456'
            atomic_json(self.receipt,value)
            with self.assertRaises(ValueError,msg=change):self.bind()
        self.assertEqual(self.paths['form'].read_bytes(),before)

    def test_changed_source_and_duplicate_local_owner_rejected(self):
        self.original.write_bytes(b'changed original')
        with self.assertRaises(ValueError):self.bind()
        self.original.write_bytes(b'synthetic invoice')
        other=self.root/'cases/other/form.json';other.parent.mkdir();atomic_json(other,{'serial':'123'})
        with self.assertRaises(ValueError):self.bind()


class NativeCreateTests(unittest.TestCase):
    browser=selected_fixture.NativeSelectionTests.browser
    plan=selected_fixture.NativeSelectionTests.plan

    def setUp(self):
        guard=patch('edge_runtime.browser_lock',nullcontext);guard.start();self.addCleanup(guard.stop)
        selected_fixture.NativeSelectionTests.setUp(self)
        lock=patch('edge_runtime.LOCK_PATH',self.root/'fixture-browser.lock');lock.start();self.addCleanup(lock.stop)
        f=read_json(self.paths['form']);f['expected_userid']='TEST001';atomic_json(self.paths['form'],f)
        p,path=self.plan()
        with patch.object(old,'run_browser',side_effect=self.browser):selection.apply(p,path,self.bundle,self.root/'select'/'output.json','select-original')
        self.folder=self.root/'create';self.folder.mkdir();self.write_calls=0;self.read_calls=0

    def freeze(self,execute=True):
        request={'case_id':'selection_fixture','parameters':{'action':'create-draft','tab_id':'99'},'request_id':'create-original','execute':execute}
        native.command(self.service,request,self.folder)
        return self.folder/'native-create-input.json'

    def mixed_fixture(self):
        m=read_json(self.paths['invoices']);before=self.root/'vat-before.json';atomic_json(before,m)
        receipt=self.root/'receipt.jpg';receipt.write_bytes(b'synthetic receipt bytes')
        files=[{'path':str(receipt),'sha256':native.sha(receipt),'name':receipt.name,'size':receipt.stat().st_size}]
        entries=[{'entry_id':'R1','amount':'2.00','source_files':files}];proofs=[]
        source=self.root/'receipt-source.json';atomic_json(source,{'synthetic':True})
        c={'case_id':'selection_fixture','expected_userid':'TEST001','entries':entries,'acknowledgements':proofs,
           'expected_amount':'2.00','claim_amount':'3.00','source_manifest':native.ref(source),
           'vat_selection':{'manifest':native.ref(before),'tickets':copy.deepcopy(m['selected_invoices'])}}
        cp=self.root/'mixed-input.json';atomic_json(cp,c)
        row={'t.tk_guid':'d'*32,'t.tk_type':'MULTITK','t.tk_code_abst':'批/1112','t.tk_total_amt':'2.00','t.tk_mod_flag':'NORMAL','t.auth_rst_desc':'正常','t.serial_no':''}
        rp=self.root/'receipt-selection.json';atomic_json(rp,{'phase':'script_completed','result':{'ok':True,'complete':True,'action':'nonvat-selection','case_id':'selection_fixture','expected_userid':'TEST001','selected_rows':[row]}})
        m['selected_invoices'].append({'guid':'d'*32,'number':'','type':'MULTITK','source_kind':'nonvat','receipt_reference':'R1','amount':'2.00','source_sha256':files[0]['sha256'],'native_row':row})
        m['original_files'].append({'path':str(receipt),'sha256':files[0]['sha256'],'source_kind':'nonvat','invoice_number_candidates':[]})
        m.update(manual_nonvat_selection={'schema':'ustc-native-nonvat-selection-v1','input':native.ref(cp),'readback':native.ref(rp)},expected_amount='3.00',expected_count=2)
        atomic_json(self.paths['invoices'],m);f=read_json(self.paths['form']);f.update(amount='3.00',expected_invoice_count=2);atomic_json(self.paths['form'],f)
        return entries,proofs

    def test_mixed_receipt_and_certified_vat_keep_independent_proofs_and_one_total(self):
        entries,proofs=self.mixed_fixture()
        with patch('finance_supplement.entry_proofs',return_value=(entries,proofs)):
            f,m,eligible,tickets=native.selection(self.paths,'selection_fixture','TEST001')
            self.assertTrue(eligible);self.assertEqual(len(tickets),2)
            self.assertEqual({t['type']for t in tickets},{'DZ','MULTITK'})
            self.assertEqual(sum(old.money(t['amount'])for t in tickets),old.money('3.00'))
            self.freeze(False)

    def test_mixed_selection_rejects_changed_vat_receipt_total_and_duplicate_guids(self):
        entries,proofs=self.mixed_fixture();original=read_json(self.paths['invoices'])
        with patch('finance_supplement.entry_proofs',return_value=(entries,proofs)):
            for change in ['vat_amount','receipt_amount','duplicate','total']:
                m=copy.deepcopy(original)
                if change=='vat_amount':m['selected_invoices'][0]['amount']='2.00'
                if change=='receipt_amount':m['selected_invoices'][1]['amount']='1.00'
                if change=='duplicate':m['selected_invoices'][1]['guid']=m['selected_invoices'][0]['guid']
                if change=='total':m['expected_amount']='4.00'
                atomic_json(self.paths['invoices'],m)
                with self.subTest(change=change),self.assertRaises(ValueError):native.selection(self.paths,'selection_fixture','TEST001')

    def runtime(self,c,method,output,extra=None,*,write=False):
        config={**c,**(extra or{})};source='(async()=>{'+native.checked_text(c['adapter'])+';return await '+method+'('+json.dumps(config,ensure_ascii=False)+');})()'
        script=Path(output).with_suffix('.js');script.write_text(source,encoding='utf-8',newline='\n')
        at='2026-10-29T13:00:00+00:00'
        if method=='reimbursementCreatePrepare':
            body={'ok':True,'case_id':c['case_id'],'expected_userid':c['expected_userid'],'creation_eligible':True,'complete':True,'financial_write':False,
                'targets':[t['native_row']for t in c['selected']],'original':{'ym.req_sno':'TEST001'},'policy':{},
                'definition_sha256':c['create_contract']['definition_sha256'],'template_sha256':c['create_contract']['template_sha256']}
        elif method=='reimbursementCreateExecute':
            self.write_calls+=1;pending=read_json(self.paths['state'].parent/'pending_write.json')
            self.assertEqual(pending['operation'],'invoice:create-draft');self.assertTrue(read_json(self.paths['invoices'])['draft_creation_requested']);self.assertTrue(write)
            body={'ok':True,'case_id':c['case_id'],'expected_userid':c['expected_userid'],'state':'created_pending_readback','serial':'123456789',
                  'token':c['token'],'marker':{'serial':'123456789'},'create_dispatched':True,'server_accepted':True}
        else:
            self.read_calls+=1;self.assertEqual(method,'reimbursementBusinessApi');self.assertFalse(write);at='2026-10-29T13:01:00+00:00'
            rows=[{'t.tk_guid':t['guid'],'t.serial_no':'123456789','t.tk_total_amt':t['amount'],'t.tk_code_abst':t['native_row']['t.tk_code_abst']}for t in c['selected']]
            body={'ok':True,'case_id':c['case_id'],'expected_userid':c['expected_userid'],'system_write':False,'business_transport':'native_http','serial':'123456789',
                  'domain':'used_invoices','complete':True,'page_context_modified':False,'bill':{'t.serial_no':'123456789','t.status':'-99','t.lc_finish':'F','t.total_amt':'1.00','t.REQ_INFO':'TEST001-Synthetic'},
                  'sections':[{'funcno':'533','complete':True,'rows':rows}]}
        envelope={'schema':'ustc-edge-operation-v2','phase':'script_completed','tab_id':'99','result':body,'executed_at_utc':at,'script':str(script),'source_sha256':native.sha(script)}
        atomic_json(output,envelope);return envelope

    def run_create(self):
        inp=self.freeze()
        with patch.object(native,'browser',side_effect=self.runtime):self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        return read_json(self.folder/'output.json')

    def test_preview_does_not_run_browser_or_set_creation_flag(self):
        inp=self.freeze(False);before=self.paths['invoices'].read_bytes()
        with patch.object(native,'browser')as browser:self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        browser.assert_not_called();self.assertEqual(self.paths['invoices'].read_bytes(),before)
        self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_successful_domestic_response_still_reads_automatic_allowance_total(self):
        f=read_json(self.paths['form']);f['native_bill_type']='2';atomic_json(self.paths['form'],f)
        inp=self.freeze();proof={'kind':'native_domestic_initial_with_automatic_allowance'}
        verified={'serial':'123456789','invoice_amount':'1.00','amount':'181.00','initial_native_allowance':'180.00'}
        with patch.object(native,'browser',side_effect=self.runtime),patch('finance_domestic_initial.reconcile',return_value=(proof,verified,{'path':'synthetic-readback','sha256':'a'*64}))as reconcile:
            self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        self.assertEqual(self.write_calls,1);self.assertEqual(self.read_calls,0);self.assertEqual(reconcile.call_args.args[0]['bill_type'],'2');self.assertTrue(reconcile.call_args.args[1]['ok'])
        result=read_json(self.folder/'output.json');self.assertEqual(result['verification']['amount'],'181.00');self.assertEqual(result['reconciliation'],proof)

    def test_creation_pending_precedes_dispatch_and_binding_needs_full_guid_readback(self):
        value=self.run_create();self.assertEqual(self.write_calls,1);self.assertTrue(value['draft_created']);self.assertFalse(value['local_bound'])
        self.assertIsNone(read_json(self.paths['form'])['serial']);self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())
        result=native.bind_created(self.paths,self.folder/'output.json','123456789');self.assertTrue(result['ok'])
        for key in ['case','form','invoices','state']:self.assertEqual(read_json(self.paths[key])['serial'],'123456789')
        self.assertFalse((self.paths['state'].parent/'pending_write.json').exists());self.assertEqual(self.write_calls,1)

    def test_bind_job_checks_default_category_then_overview_warns_only_on_exclusion(self):
        from assistant_job import run as run_job
        from finance_business_api import category_candidate_input
        from test_reimbursement_standards import profile, rule

        form = read_json(self.paths['form'])
        fund = 'WW0000000777'
        form['funding'] = [{'code':fund, 'amount':'1.00'}]
        atomic_json(self.paths['form'], form)
        library = self.root/'ledger'/'standards'/'profiles'
        library.mkdir(parents=True)
        standards = profile()
        standards['rules'] = [rule() | {'rule_id':'physics.expense', 'scope':{'funding_code':fund},
            'statement':'仅列项目开支。细则明确办公费、通信费、劳务费和餐饮费不列支。',
            'effect':{'action':'required','target':'funding.verify_research_use','value':True}}]
        atomic_json(library/'fixture.json', standards)
        self.run_create()
        case_id = form['case_id']
        folder = self.service.jobs/case_id/('j_'+'b'*24)
        folder.mkdir(parents=True)
        request_path = folder/'request.json'
        request = {'case_id':case_id, 'operation':'record_result',
                   'parameters':{'kind':'bind-serial','serial':'123456789'}, 'execute':False,
                   'workspace':str(self.root), 'material_roots':[str(self.root)], 'python':sys.executable,
                   'revision':self.service.revision(case_id)}

        class SuccessfulBind:
            pid = 1
            def wait(self, timeout):
                return 0

        def bind(*args, **kwargs):
            value = native.bind_created(self.paths, self.folder/'output.json', '123456789')
            kwargs['stdout'].write(json.dumps(value))
            return SuccessfulBind(), None

        def candidate(service, form, userid, tab, directory, environment):
            self.assertEqual((form['serial'], userid, tab), ('123456789', 'TEST001', '99'))
            self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())
            self.assertNotIn('expense_categories', category_candidate_input(form, userid, tab, health=True))
            data = {'ok':True, 'complete':True, 'case_id':case_id, 'serial':form['serial'],
                'expected_userid':userid, 'action':'category-candidates', 'business_transport':'native_http',
                'system_write':False, 'save_dispatched':False,
                'groups':[{'current':{'group':'合成组','group_key':'合成组!P!1','project':'',
                    'subject':'90001','subject_name':'办公费'}, 'candidates':[
                    {'t.jj_subj':'90001','t.jj_subjname':'办公费','t.select_flag':'已选'},
                    {'t.jj_subj':'90002','t.jj_subjname':'图书资料费','t.select_flag':''},
                    {'t.jj_subj':'90003','t.jj_subjname':'通信费','t.select_flag':''}]}]}
            target = directory/'candidates.json'
            atomic_json(target, data)
            return data, target

        atomic_json(request_path, request)
        with patch('assistant_api.AssistantService.command', return_value=['synthetic bind']), patch(
                'assistant_job.start_command', side_effect=bind), patch(
                'finance_category_health.read_defaults', side_effect=candidate) as checked:
            run_job(request_path)
        checked.assert_called_once()
        self.assertEqual(read_json(folder/'status.json')['status'], 'completed')
        self.assertEqual(self.write_calls, 1)
        summary = self.service.overview(case_id)
        warning, = summary['default_category_warnings']
        self.assertEqual(warning['subject_name'], '办公费')
        self.assertEqual(warning['funding_basis'], 'planned_single_funding')
        self.assertEqual(warning['rules'][0]['rule_id'], 'physics.expense')
        self.assertEqual(warning['candidates'], [{'subject':'90002','subject_name':'图书资料费'}])
        self.assertFalse(read_json(self.paths['form']).get('expense_categories'))
        self.assertTrue({'health.json','candidates.json'} <= {row['name'] for row in read_json(folder/'status.json')['artifacts']})

        from finance_category_health import after_bind
        def allowed(*args):
            data, path = candidate(*args)
            group = data['groups'][0]
            group['current'].update(subject='90002', subject_name='图书资料费')
            group['candidates'][0]['t.select_flag'] = ''
            group['candidates'][1]['t.select_flag'] = '已选'
            atomic_json(path, data)
            return data, path
        with patch('finance_category_health.read_defaults', side_effect=allowed):
            after_bind(self.service, self.paths, '123456789', 'allowed_fixture', {})
        summary = self.service.overview(case_id)
        self.assertNotIn('default_category_warnings', summary)
        self.assertNotIn('default_category_check', summary)
        self.assertEqual(self.write_calls, 1)

    def test_changed_request_cannot_replay_original_creation(self):
        self.run_create();other=self.root/'second';other.mkdir()
        with self.assertRaises(ValueError):native.command(self.service,{'case_id':'selection_fixture','parameters':{'action':'create-draft','tab_id':'99'},'request_id':'changed','execute':True},other)
        self.assertEqual(self.write_calls,1)

    def test_readback_failure_resumes_only_reading_original_created_claim(self):
        inp=self.freeze()
        def fail_read(c,method,*args,**kwargs):
            if method=='reimbursementBusinessApi':raise TimeoutError('independent read failed')
            return self.runtime(c,method,*args,**kwargs)
        with patch.object(native,'browser',side_effect=fail_read):
            with self.assertRaises(TimeoutError):native.run(inp,self.folder/'output.json')
        original=(self.folder/'native-create.json').read_bytes();out=self.root/'resume';out.mkdir()
        with patch.object(native,'browser',side_effect=self.runtime):self.assertEqual(native.run(inp,out/'output.json',resume=True),0)
        self.assertEqual(self.write_calls,1);self.assertEqual(self.read_calls,1);self.assertEqual((self.folder/'native-create.json').read_bytes(),original)
        native.bind_created(self.paths,out/'output.json','123456789')

    @patch('sys.platform', 'darwin')
    def test_original_marker_recovery_consumes_structured_runtime_result(self):
        value=self.run_create();c=native.checked(value['input']);path=self.folder/'native-create.json'
        envelope=read_json(path);body=envelope['result'];envelope.update(phase='await_original_marker',result_marker='reimbursement-result-'+'a'*32);atomic_json(path,envelope)
        folder=self.root/'marker-result';folder.mkdir()
        with patch('finance_backend.assert_original_transport'),patch('edge_runtime.read_marker',return_value=body)as marker:
            result,receipt,_=native.original_result(c,path,folder/'output.json',resume=True)
        self.assertEqual(result,body);self.assertFalse(native.checked(receipt)['script_reexecuted']);marker.assert_called_once()

    def test_complete_guid_set_requires_no_extra_or_missing_or_duplicate_ticket(self):
        value=self.run_create();c=native.checked(value['input']);original=native.checked(value['original_creation']);observed=native.checked(value['readback'])
        for mutation in ['extra','missing','duplicate','amount','actor','earlier']:
            bad=copy.deepcopy(observed);rows=bad['result']['sections'][0]['rows']
            if mutation=='extra':rows.append({**rows[0],'t.tk_guid':'b'*32})
            elif mutation=='missing':rows.clear()
            elif mutation=='duplicate':rows.append(rows[0])
            elif mutation=='amount':rows[0]['t.tk_total_amt']='2.00'
            elif mutation=='actor':bad['result']['bill']['t.REQ_INFO']='OTHER-Synthetic'
            else:bad['executed_at_utc']='2026-10-29T12:59:00+00:00'
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):native.verify_used(c,original['result'],bad,original['executed_at_utc'])

    def test_metadata_or_source_drift_and_bound_case_stop_before_dispatch(self):
        inp=self.freeze();m=read_json(self.paths['invoices']);m['selected_invoices'][0]['amount']='2.00';atomic_json(self.paths['invoices'],m)
        with patch.object(native,'browser')as browser:
            with self.assertRaises(ValueError):native.run(inp,self.folder/'output.json')
        browser.assert_not_called();self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_partial_local_binding_can_finish_without_creating_again(self):
        self.run_create();f=read_json(self.paths['form']);f['serial']='123456789';atomic_json(self.paths['form'],f)
        result=native.bind_created(self.paths,self.folder/'output.json','123456789');self.assertTrue(result['ok']);self.assertEqual(self.write_calls,1)

    def test_wrong_serial_or_modified_receipt_keeps_original_pending(self):
        self.run_create()
        with self.assertRaises(ValueError):native.bind_created(self.paths,self.folder/'output.json','999999999')
        value=read_json(self.folder/'output.json');p=Path(value['readback']['path']);p.write_text(p.read_text()+' ')
        with self.assertRaises(ValueError):native.bind_created(self.paths,self.folder/'output.json','123456789')
        self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())

    def test_unknown_create_is_bound_only_by_complete_unique_original_guid_ownership(self):
        inp=self.freeze()
        def actual(c,method,output,extra=None,**kwargs):
            envelope=self.runtime(c,method,output,extra,**kwargs)
            if method=='reimbursementCreateExecute':
                body=envelope['result'];body.update(ok=False,state='create_result_unknown',marker={'case_id':c['case_id'],'userid':c['expected_userid'],'token':c['token'],'create_dispatched':True});body.pop('serial');body.pop('server_accepted')
            elif extra and extra.get('action')=='bills-list':
                bill=envelope['result']['bill'];envelope['result']={'ok':True,'case_id':c['case_id'],'expected_userid':c['expected_userid'],'action':'bills-list','complete':True,'account_scope':'current_applicant','business_transport':'native_http','system_write':False,'total_records':1,'rows':[bill]}
            atomic_json(output,envelope);return envelope
        with patch.object(native,'browser',side_effect=actual):self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        value=read_json(self.folder/'output.json');self.assertEqual(value['reconciliation']['original_creation_outcome'],'unknown_preserved');self.assertFalse(value['reconciliation']['creation_replayed']);self.assertEqual(self.write_calls,1)
        self.assertFalse(native.checked(value['original_creation'])['result']['ok'])
        result=native.bind_created(self.paths,self.folder/'output.json','123456789');self.assertTrue(result['ok']);self.assertEqual(self.write_calls,1)


if __name__=='__main__':unittest.main()
