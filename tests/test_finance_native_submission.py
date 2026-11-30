"""提交选项的合成任务/独立回读；不接触真实财务写入。"""
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from assistant_api import AssistantService,atomic_json,read_json
import finance_native_submission as native
from submission import view_plan


# 选项默认值使用合成配置，不读取维护者本机的专项选项。
_option_profiles = patch('finance_options.PROFILES', Path(__file__).resolve().parent/'fixtures/synthetic_option_profiles.json')


def setUpModule():
    _option_profiles.start()


def tearDownModule():
    _option_profiles.stop()


class NativeSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.service=AssistantService(self.root,[self.root]);self.service.new_case('submission_fixture');self.bundle,self.paths=self.service.resolve('submission_fixture')
        form=read_json(self.paths['form']);form.update(serial='123',amount='1.00',expected_userid='TEST001',contract={'exists':False})
        form['basic']['fields'].update({'t-abst':'Synthetic purpose','t-req_mobile':'13000000000'});atomic_json(self.paths['form'],form)
        self.plan=view_plan(form,'TEST001','synthetic user authorization');self.folder=self.root/'options';self.folder.mkdir();self.writes=0
        self.original={'print':'Y','proofs':[{'name':'form_proof_choose_1','ord':'1','type':'合同号','guid':'合同号','cells':['合同号','共0笔','说明'],'selected':'Y','contract':True},
            {'name':'form_proof_choose_2','ord':'2','type':'材料申请','guid':'original-guid','cells':['材料申请','共1笔','说明'],'selected':'Y','contract':False}]}
        self.target=copy.deepcopy(self.original);self.target['print']='N';self.target['proofs'][0]['selected']='N'
        self.target['proofs'][0]['cells'][2]=''

    def freeze(self,execute=True,action='options',folder=None):
        folder=folder or self.folder
        native.command(self.service,{'case_id':'submission_fixture','parameters':{'action':action,'plan':self.plan,'tab_id':'99'},'request_id':action+'-original','execute':execute},folder)
        return folder/'native-submission-input.json'

    def runtime(self,c,method,output,extra=None):
        output=Path(output);output.parent.mkdir(exist_ok=True);path=output.with_suffix('.js');path.write_text(native.script(c,method,extra))
        if method=='reimbursementSubmissionOptions':
            self.writes+=1;self.assertTrue((self.paths['state'].parent/'pending_write.json').exists());at='2026-10-29T13:01:00+00:00'
            result={'ok':True,'action':'submission-options-save','case_id':c['case_id'],'serial':c['serial'],'expected_userid':c['expected_userid'],'save_dispatched':True,'state':'saved_independent_readback_required'}
        else:
            after=c['action']=='inspect';at='2026-10-29T13:02:00+00:00'if after else'2026-10-29T13:00:00+00:00'
            result={'ok':True,'complete':True,'action':'submission-options-prepare','case_id':c['case_id'],'serial':c['serial'],'expected_userid':c['expected_userid'],
                'business_transport':'native_http','system_write':False,'save_dispatched':False,'definition_sha256':c['submission_contract']['definition_sha256'],
                'original':copy.deepcopy(self.target if after else self.original),'target':copy.deepcopy(self.target),'changes':[{'kind':'print','value':'N'}]}
        value={'phase':'script_completed','tab_id':'99','result':result,'script':str(path),'source_sha256':native.sha(path),'executed_at_utc':at,'dispatch_intent_at_utc':at}
        atomic_json(output,value);return value

    def save_and_read(self):
        inp=self.freeze()
        with patch.object(native,'browser',side_effect=self.runtime):self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        pending=read_json(self.paths['state'].parent/'pending_write.json');out=self.root/'read';out.mkdir();inp=self.freeze(False,'inspect',out)
        with patch.object(native,'browser',side_effect=self.runtime):self.assertEqual(native.run(inp,out/'output.json'),0)
        return pending,read_json(out/'output.json')

    def freeze_stage(self, *, execute=True, tab='99', name='current_options'):
        folder = self.root/name
        folder.mkdir()
        request = {'case_id': 'submission_fixture', 'operation': 'stage',
                   'parameters': {'stage': 'options', 'tab_id': tab}, 'execute': execute, 'request_id': name}
        from finance_transport_policy import check_dispatch
        check_dispatch(request)
        self.service.command(request, folder)
        return folder/'native-submission-input.json'

    def stage_runtime(self, c, method, output, extra=None):
        from finance_options import needs_owner, option_value
        output = Path(output)
        adapter = output.with_suffix('.js')
        adapter.write_text(native.script(c, method, extra))
        identity = {k:c[k] for k in ('case_id','serial','expected_userid')}
        now = datetime(2028, 1, 1, 13, tzinfo=timezone.utc) + timedelta(minutes=getattr(self, 'calls', 0))
        self.calls = getattr(self, 'calls', 0) + 1
        if method == 'reimbursementSubmissionOptions':
            self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())
            self.writes += 1
            self.original = copy.deepcopy(extra['expected_plan']['target'])
            result = {'ok': True, 'action': 'submission-options-save', 'state': 'saved_independent_readback_required',
                      'save_dispatched': True, **identity}
        else:
            options = c['effective_options']
            print_target = 'Y' if option_value(options, 'delegate_finance_print') else 'N'
            original = copy.deepcopy(self.original)
            changes = [{'kind':'print','value':print_target}] if original['print'] != print_target else []
            result = {'ok':True, 'action':'submission-options-prepare', 'complete':True,
                      'business_transport':'native_http', 'save_dispatched':False, 'system_write':False,
                      'definition_sha256':c['submission_contract']['definition_sha256'], **identity,
                      'effective_options':options, 'requires_owner_confirmation':needs_owner(options),
                      'original':original, 'target':{**original, 'print':print_target}, 'changes':changes,
                      'basic_options':None}
        observed = {'phase':'script_completed', 'tab_id':c['tab_id'], 'script':str(adapter),
                    'source_sha256':native.sha(adapter), 'result':result, 'dispatch_intent_at_utc':now.isoformat(),
                    'executed_at_utc':(now + timedelta(seconds=1)).isoformat()}
        atomic_json(output, observed)
        return observed

    def test_stage_options_matches_without_pending_or_write(self):
        form = read_json(self.paths['form'])
        form['delivery'] = {'originals_required': False}
        atomic_json(self.paths['form'], form)
        inp = self.freeze_stage()
        with patch.object(native, 'browser', side_effect=self.stage_runtime):
            self.assertEqual(native.run(inp, inp.parent/'output.json'), 0)
        report = read_json(inp.parent/'output.json')['result']
        self.assertEqual(report['state'], 'already_matches')
        self.assertEqual(report['effective_options']['delegate_finance_print']['source'], '合成电子交付规则')
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.writes, 0)
        self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_stage_option_override_is_frozen_then_saved_and_independently_acked(self):
        form = read_json(self.paths['form'])
        form['delivery'] = {'originals_required': False}
        atomic_json(self.paths['form'], form)
        self.service.update_case('submission_fixture', 'form', {'options': {
            'delegate_finance_print': {'value': False, 'source': '合成裁决'}}},
            self.service.revision('submission_fixture'))
        inp = self.freeze_stage()
        with patch.object(native, 'browser', side_effect=self.stage_runtime), patch('finance_options.resolve_options', side_effect=AssertionError):
            self.assertEqual(native.run(inp, inp.parent/'output.json'), 0)
        self.assertEqual((self.writes, self.calls), (1, 3))
        ack = read_json(inp.parent/'operator_readback_ack.json')
        self.assertEqual(ack['outcome'], 'saved')
        self.assertFalse(ack['native_submission_options_readback']['delegate_finance_print'])
        self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_stage_options_recovers_frozen_save_after_current_adapter_changes(self):
        from reimburse import acknowledge

        inp = self.freeze_stage()
        saved = inp.parent/'output.json'
        marker = 'reimbursement-result-' + 'a' * 32
        captured = {}
        def interrupted(c, method, output, extra=None):
            receipt = self.stage_runtime(c, method, output, extra)
            if method == 'reimbursementSubmissionOptions':
                captured.update(receipt['result'])
                receipt.update(phase='await_original_marker', result_marker=marker,
                               result={'ok':False, 'state':'unknown'})
                atomic_json(output, receipt)
            return receipt

        with patch.object(native, 'browser', side_effect=interrupted):
            self.assertEqual(native.run(inp, saved), 2)
        original = saved.read_bytes()
        folder = self.root/'options_recover'
        folder.mkdir()
        output = folder/'output.json'
        with patch('finance_http.source', side_effect=AssertionError('当前源码不能参与旧任务')), patch(
                'finance_options.resolve_options', side_effect=AssertionError('当前选项配置不能参与旧任务')), patch(
                'edge_runtime.browser_lock'), patch('finance_backend.assert_original_transport'), patch(
                'edge_runtime.read_marker', return_value=captured) as read_marker, patch(
                'finance_native_submission.browser', side_effect=self.stage_runtime):
            self.assertEqual(native.run(inp, output, recover=True), 0)
            result = acknowledge(self.paths, output, '核对原选项独立回读', 'saved')
        read_marker.assert_called_once_with(marker, '99', timeout=45)
        self.assertTrue(result['pending_cleared'])
        self.assertEqual(saved.read_bytes(), original)
        self.assertEqual(self.writes, 1)

    def test_affirmative_options_only_read_and_report_materials(self):
        for key in ['contract_exists', 'fixed_asset_form_exists']:
            form = read_json(self.paths['form'])
            form['options'] = {key: {'value': True, 'source': '合成案覆盖'}}
            atomic_json(self.paths['form'], form)
            inp = self.freeze_stage(name=key)
            with self.subTest(key=key), patch.object(native, 'browser', side_effect=self.stage_runtime):
                self.assertEqual(native.run(inp, inp.parent/'output.json'), 0)
            report = read_json(inp.parent/'output.json')['result']
            self.assertEqual(report['state'], 'owner_confirmation_required')
            self.assertEqual(report['requires_owner_confirmation'], [key])
            self.assertFalse(report['save_dispatched'])
        self.assertEqual((self.writes, self.calls), (0, 2))

    def test_options_defaults_are_read_from_profile_and_legacy_values_survive(self):
        from finance_options import resolve_options
        delivery = {'originals_required': False, 'mode': 'self_print', 'delegate_finance_print': False}
        form = {'delivery':delivery, 'funding':[{'code':'WW0000000777'}],
                'basic':{'fields':{'t-is_have_changefee':'Y'}}, 'contract':{'exists':True,'source':'合成旧案'}}
        options = resolve_options(form)
        self.assertIs(options['delegate_finance_print']['value'], True)
        self.assertIs(options['includes_project_leader_expenses']['value'], True)
        self.assertIs(options['contract_exists']['value'], True)
        self.assertEqual(options['return_location']['value'], '退单地点')
        from finance_options import PROFILES
        profile = read_json(PROFILES)
        profile['profiles'][1]['options']['delegate_finance_print']['value'] = False
        local = self.root/'synthetic_option_profiles.json'
        atomic_json(local, profile)
        self.assertIs(resolve_options(form, profile_path=local)['delegate_finance_print']['value'], False)

    def test_preview_is_offline_and_creates_no_pending(self):
        inp=self.freeze(False)
        with patch.object(native,'browser')as browser:self.assertEqual(native.run(inp,self.folder/'output.json'),0)
        browser.assert_not_called();self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_draft_options_authority_does_not_authorize_workflow_submission(self):
        from submission import validate_plan
        self.plan.update(submit_authorized=False,draft_options_authorized=True)
        self.freeze()
        with self.assertRaisesRegex(ValueError,'明确授权'):validate_plan(self.plan,read_json(self.paths['form']))
        self.plan.pop('draft_options_authorized');other=self.root/'denied';other.mkdir()
        with self.assertRaisesRegex(ValueError,'做单选项'):self.freeze(folder=other)

    def test_original_pending_full_readback_and_acknowledgement(self):
        pending,observed=self.save_and_read();verified=native.verify_ack(self.paths,pending,observed,'saved')
        self.assertEqual(verified['proof_groups'],2);self.assertFalse(verified['delegate_finance_print']);self.assertFalse(verified['workflow_started_by_action'])
        from reimburse import acknowledge
        result=acknowledge(self.paths,self.root/'read'/'output.json','核对全部合同/打印和其他辅助证据','saved')
        self.assertTrue(result['pending_cleared']);self.assertEqual(self.writes,1);self.assertFalse((self.paths['state'].parent/'pending_write.json').exists())

    def test_independent_readback_must_preserve_other_proofs_and_be_later(self):
        pending,observed=self.save_and_read()
        for mutation in ['other_proof','print','earlier','actor']:
            bad=copy.deepcopy(observed)
            if mutation=='other_proof':bad['result']['original']['proofs'][1]['selected']='N'
            elif mutation=='print':bad['result']['original']['print']='Y'
            elif mutation=='actor':bad['result']['expected_userid']='OTHER'
            else:bad['dispatch_intent_at_utc']='2026-10-29T13:00:30+00:00'
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):native.verify_ack(self.paths,pending,bad,'saved')

    def test_cannot_release_unknown_original_from_unchanged_fields(self):
        pending,observed=self.save_and_read();path=Path(pending['verification']['save_receipt']);saved=read_json(path)
        saved['phase']='dispatched';atomic_json(path,saved)
        with self.assertRaises(ValueError):native.verify_ack(self.paths,pending,observed,'saved')
        self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())

    def test_completed_option_response_can_record_unchanged_original(self):
        pending,observed=self.save_and_read();path=Path(pending['verification']['save_receipt']);saved=read_json(path)
        saved['result'].update(steps=[{'kind':'print','value':'N','state':'accepted','native_response':'pass'}],requests=[{'status':'received'}])
        atomic_json(path,saved);observed['result']['original']=copy.deepcopy(self.original)
        # Original contract proof was Y, so the untouched cells must remain too.
        verified=native.verify_ack(self.paths,pending,observed,'not_applied');self.assertEqual(verified['outcome'],'not_applied')
        for mutation in ['unknown','judge','partial']:
            bad=copy.deepcopy(saved)
            if mutation=='unknown':bad['result']['requests'][0]['status']='unknown'
            elif mutation=='judge':bad['result']['steps'][0]['native_response']='judge:confirm'
            else:bad['result']['steps']=[]
            atomic_json(path,bad)
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):native.verify_ack(self.paths,pending,observed,'not_applied')

    def test_changed_form_stops_before_browser(self):
        inp=self.freeze();f=read_json(self.paths['form']);f['amount']='2.00';atomic_json(self.paths['form'],f)
        with patch.object(native,'browser')as browser:
            with self.assertRaises(ValueError):native.run(inp,self.folder/'output.json')
        browser.assert_not_called()

    def test_changed_request_cannot_overwrite_original_pending(self):
        self.save_and_read();path=self.paths['state'].parent/'pending_write.json';original=path.read_bytes()
        other=self.root/'changed-request';other.mkdir();inp=self.freeze(True,'options',other)
        with patch.object(native,'browser',side_effect=self.runtime):
            with self.assertRaises(ValueError):native.run(inp,other/'output.json')
        self.assertEqual(path.read_bytes(),original);self.assertEqual(self.writes,1)

    def test_readback_source_and_prepared_receipt_sha_are_checked(self):
        pending,observed=self.save_and_read();Path(observed['script']).write_text('arbitrary source')
        with self.assertRaises(ValueError):native.verify_ack(self.paths,pending,observed,'saved')
        pending2,observed2=copy.deepcopy(pending),copy.deepcopy(observed)
        p=Path(pending2['verification']['prepare']['path']);p.write_text(p.read_text()+' ')
        with self.assertRaises(ValueError):native.verify_ack(self.paths,pending2,observed2,'saved')

    def test_recovery_reads_original_once_and_never_resaves(self):
        pending,_=self.save_and_read();output=self.root/'recover'/'output.json';output.parent.mkdir()
        original=Path(pending['verification']['save_receipt']).read_bytes()
        with patch.object(native,'browser',side_effect=self.runtime):
            self.assertEqual(native.run(self.folder/'native-submission-input.json',output,recover=True),0)
        observed=read_json(output)
        self.assertTrue(native.verify_ack(self.paths,pending,observed,'saved')['independent_http_readback'])
        self.assertEqual(self.writes,1)
        self.assertEqual(Path(pending['verification']['save_receipt']).read_bytes(),original)

    def test_recovery_different_marker_does_not_release_pending(self):
        pending,observed=self.save_and_read();saved=read_json(pending['verification']['save_receipt'])
        saved['result_marker']='reimbursement-result-'+('b'*32)
        target=self.root/'different-marker.json';atomic_json(target,saved);observed['original_save_recovery']=native.ref(target)
        with self.assertRaisesRegex(ValueError,'恢复身份'):native.verify_ack(self.paths,pending,observed,'saved')
        self.assertTrue((self.paths['state'].parent/'pending_write.json').exists())


if __name__=='__main__':unittest.main()
