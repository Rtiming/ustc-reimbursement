import contextlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from build_extension import render_native_bridge
import finance_access as access
import finance_auth as auth
import ustc_cas as cas


class Page:
    def __init__(self, urls, observation=None):
        self.urls = urls
        self.observation = observation or {'state':'login_required'}
        self.clock = 0
        self.checks = 0

    @property
    def url(self):
        return self.urls[min(self.clock, len(self.urls) - 1)]

    def evaluate(self, _expression):
        self.checks += 1
        return self.observation

    def wait_for_timeout(self, _delay):
        self.clock += 1


class SharedCasTest(unittest.TestCase):
    def test_extension_contains_current_shared_function(self):
        worker = (ROOT / 'extension/native_bridge.js').read_text(encoding='utf-8')
        self.assertEqual(render_native_bridge(worker),worker)
        self.assertNotIn("document.createElement('form')", cas.native_function())
        self.assertNotIn('HTMLFormElement', cas.native_function())

    def test_browser_checks_return_no_page_supplied_values_or_unknown_status(self):
        self.assertNotIn('submitUstcCas',cas.inspection_expression())
        result = cas.observe(lambda _: {'state':'challenge_required','login_verified':True,
                                       'password_ready':'sensitive','unexpected':'sensitive'})
        self.assertEqual(result,{'state':'challenge_required','login_verified':False})
        self.assertEqual(cas.observe(lambda _: {'state':'sensitive'})['state'],'observation_unavailable')
        with self.assertRaises(ValueError):
            cas.inspection_expression('new-finance-target')

    def test_owner_wait_checks_site_marker_after_challenge_and_redirect(self):
        origin = 'https://service.ustc.edu.cn'
        page = Page(['https://id.ustc.edu.cn/cas/login?ticket=sensitive', 'https://service.ustc.edu.cn.invalid',
                     'http://service.ustc.edu.cn', origin, origin, origin], {'state':'challenge_required'})
        checked = []
        def ready():
            checked.append(page.url)
            return True
        with patch.object(cas.time,'monotonic',side_effect=lambda:page.clock):
            value = cas.wait_for_owner_login(page, site='publicity', site_ready=ready, timeout=8)
        self.assertEqual(value,{'state':'site_ready','site':'publicity','login_verified':True})
        self.assertEqual(checked,[origin]*3)
        self.assertEqual(page.checks,1)

    def test_owner_wait_timeout_preserves_only_challenge_signal(self):
        page = Page(['https://id.ustc.edu.cn/cas/login?ticket=sensitive'],{'state':'challenge_required','error':'sensitive'})
        with patch.object(cas.time,'monotonic',side_effect=lambda:page.clock):
            result = cas.wait_for_owner_login(page, site='classroom',site_ready=lambda:self.fail('wrong origin'),timeout=2)
        self.assertFalse(result['login_verified'])
        self.assertEqual(result['last_observation'],'challenge_required')
        self.assertNotIn('sensitive',json.dumps(result))

    @patch('sys.platform','win32')
    def test_unready_controls_wait_and_never_open_vault(self):
        unready={'state':'login_controls_not_ready','controls_ready':False,'login_verified':False}
        login={'state':'login_required','service_host':'cwzh.ustc.edu.cn','controls_ready':True,
               'username_ready':False,'password_ready':False,'login_verified':False}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'original.json'
            with patch.object(access,'tabs',return_value=['123']), patch.object(access,'snapshot',side_effect=[unready,login]), \
                 patch.object(access.time,'sleep'), patch.object(access,'evaluate') as run:
                result=access.ensure('123','request-1',path,session_only=True)
                run.assert_not_called()
            self.assertEqual(result['state'],'owner_login_required')
            self.assertFalse(result['credential_accessed'])
            with patch.object(access,'snapshot',return_value=unready),patch('edge_runtime.browser_lock',side_effect=contextlib.nullcontext), \
                 patch.object(auth,'configuration') as vault:
                result=auth.use_credentials('fixture_case','request-1','123',Path(tmp)/'vault.json')
            self.assertEqual(result['state'],'login_controls_not_ready')
            self.assertFalse(result['credential_accessed'])
            vault.assert_not_called()


class RegisteredOwnerResumeTest(unittest.TestCase):
    def setUp(self):
        from assistant_api import AssistantService
        from types import SimpleNamespace
        from hashlib import sha256
        import finance_login_resume
        self.flow = finance_login_resume
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = AssistantService(self.root,[self.root])
        self.case = 'fixture_case'
        self.service.new_case(self.case)
        self.job = 'j_' + 'f' * 24
        self.folder = self.service.jobs/self.case/self.job
        self.folder.mkdir(parents=True)
        self.source = self.folder/'output.json'
        self.identity = {'platform':'win32','backend':'edge_native_messaging','tab_id_namespace':'fixture'}
        self.epoch = 'c' * 32
        self.binding = {'window_id':'17','browser_instance_sha256':sha256(self.epoch.encode()).hexdigest()}
        self.proof = {'tab_id':'31','request_id':'original','session_only':True,'browser_transport':self.identity,
                      'result':{'state':'challenge_required','login_verified':False,'owner_verification':self.binding}}
        self.original = {'case_id':self.case,'request_id':'original','operation':'access','execute':True,'parameters':{'tab_id':'31'}}
        self.source.write_text(json.dumps(self.proof))
        (self.folder/'request.json').write_text(json.dumps(self.original))
        self.digest = sha256(self.source.read_bytes()).hexdigest()
        (self.folder/'status.json').write_text(json.dumps({'status':'failed','artifacts':[
                {'artifact_id':'a0','path':str(self.source),'sha256':self.digest}]}))
        self.params = {'action':'resume-login','tab_id':'31','job_id':self.job,'artifact_id':'a0'}
        self.request = {'operation':'access','case_id':self.case,'request_id':'after-owner','execute':False,'parameters':self.params}
        self.args = SimpleNamespace(case_id=self.case,tab_id='31',original_request_id='original',source=self.source,source_sha=self.digest)

    def test_formal_read_reuses_original_challenge_and_verifies_only_the_business_page(self):
        from hashlib import sha256
        self.assertIn(str(self.source),self.service.command(self.request,self.root))
        values = [{'state':'owner_login_pending','login_verified':False}, {'state':'finance_home','login_verified':False},
                  {'state':'ready','login_verified':True}]
        replies = [json.dumps({**v,'tab_id':'31','window_id':'17','ignored':'fixture-private'}) for v in values]
        with patch.object(sys,'platform','win32'),patch.object(self.flow,'mac_native_enabled',return_value=False), \
             patch.object(self.flow,'transport_identity',return_value=self.identity), \
             patch.object(self.flow,'bridge_status',return_value={'ready':True,'epoch':self.epoch}), \
             patch('edge_runtime.browser_lock',side_effect=contextlib.nullcontext),patch('windows_edge_bridge.request',side_effect=replies) as native, \
             patch('finance_auth.use_credentials') as vault:
            seen = [self.flow.resume(self.args) for _ in values]
        self.assertEqual([v['state'] for v in seen],[v['state'] for v in values])
        self.assertEqual([v['login_verified'] for v in seen],[False,False,True])
        self.assertTrue(all(not v['credential_accessed'] and not v['login_submitted'] for v in seen))
        self.assertNotIn('fixture-private',json.dumps(seen))
        self.assertEqual(sha256(self.source.read_bytes()).hexdigest(),self.digest)
        vault.assert_not_called()
        for call in native.call_args_list:
            self.assertEqual(call.args,('portal-access',{'tab_id':'31','action':'observe-login','expected_epoch':self.epoch,'expected_window_id':'17'}))

    def test_wrong_receipt_tab_case_or_browser_does_not_reach_native(self):
        from assistant_contract import APIError
        for changed in ({'tab_id':'32'},{'artifact_id':'a9'},{'job_id':'j_'+'0'*24}):
            with self.assertRaises(APIError):
                self.service.command({**self.request,'parameters':{**self.params,**changed}},self.root)
        with self.assertRaises(APIError):
            self.service.command({**self.request,'execute':True},self.root)
        for stored in ({**self.proof,'case_id':'other_case'}, {**self.proof,'request_id':'different'},
                       {**self.proof,'result':{'state':'login_required'}},
                       {**self.proof,'result':{'state':'challenge_required'}}):
            with self.assertRaises(ValueError):
                self.flow.original_challenge(stored,self.case,'31','original')
        with patch.object(sys,'platform','win32'),patch.object(self.flow,'mac_native_enabled',return_value=False), \
             patch.object(self.flow,'transport_identity',return_value=self.identity), \
             patch.object(self.flow,'bridge_status',return_value={'ready':True,'epoch':'a'*32}), \
             patch('edge_runtime.browser_lock',side_effect=contextlib.nullcontext),patch('windows_edge_bridge.request') as native:
            with self.assertRaisesRegex(ValueError,'original_browser_changed'):
                self.flow.resume(self.args)
            self.source.write_text('{}')
            with self.assertRaisesRegex(ValueError,'source_changed'):
                self.flow.resume(self.args)
            native.assert_not_called()

    def test_mac_observation_is_bound_to_original_window(self):
        from contextlib import ExitStack
        status = {'ready': True, 'epoch': self.epoch}
        target = {'expected_window_id': '17'}
        response = {'state': 'owner_login_pending', 'login_verified': False,
                    'tab_id': '31', 'window_id': '17'}
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.flow, 'mac_native_enabled', return_value=True))
            stack.enter_context(patch.object(self.flow, 'bridge_status', return_value=status))
            stack.enter_context(patch.object(self.flow, 'mac_target', return_value=target))
            native = stack.enter_context(patch('mac_edge_bridge._request', return_value=json.dumps(response)))
            current, recorded = self.flow.observe_original_tab('31', self.binding)
            self.assertEqual(current, {'state': 'owner_login_pending', 'login_verified': False})
            self.assertEqual(recorded, self.binding)
            native.assert_called_once_with('portal-access', {'action': 'observe-login', 'tab_id': '31',
                'expected_epoch': self.epoch, 'expected_window_id': '17'}, timeout=15, current=status)
            target['expected_window_id'] = '18'
            with self.assertRaisesRegex(ValueError, 'original_window_changed'):
                self.flow.observe_original_tab('31', self.binding)
            self.assertEqual(native.call_count, 1)

    def test_original_ensure_records_the_challenge_for_future_read_only_observations(self):
        stop={'state':'challenge_required','login_verified':False}
        receipt=self.root/'login.json'
        with patch.object(sys,'platform','win32'),patch.object(access,'tabs',return_value=['31']), \
             patch.object(access,'snapshot',return_value=stop),patch.object(access,'transport_identity',return_value=self.identity), \
             patch.object(self.flow,'observe_original_tab',return_value=({'state':'owner_login_pending'},self.binding)), \
             patch.object(access,'evaluate') as action:
            result=access.ensure('31','original',receipt,session_only=True)
        self.assertEqual(result['state'],'challenge_required')
        self.assertEqual(json.loads(receipt.read_text())['result']['owner_verification'],self.binding)
        action.assert_not_called()

    def test_capture_preserves_handoff_when_the_bridge_or_binding_is_unavailable(self):
        stop={'state':'challenge_required','login_verified':False}
        with patch.object(self.flow,'observe_original_tab',side_effect=RuntimeError('fixture')):
            self.assertIs(self.flow.bind_owner_challenge('31',stop),stop)
        with patch.object(self.flow,'observe_original_tab',return_value=({'state':'owner_login_pending'},self.binding)):
            bound=self.flow.bind_owner_challenge('31',stop)
        self.assertEqual(bound['owner_verification'],self.binding)
        self.assertFalse(bound['login_verified'])


if __name__ == '__main__':
    unittest.main()
