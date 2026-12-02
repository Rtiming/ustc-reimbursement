import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import contextlib
import io
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import finance_access as access


class AutofillLoginTest(unittest.TestCase):
    def test_official_contract_good_and_rejections(self):
        if not shutil.which('node'):
            self.skipTest('Node.js开发测试运行时未安装')
        env = dict(os.environ, CAS_AUTOFILL_SOURCE=access.autofill_login_source('TESTER'))
        subprocess.run(['node', str(ROOT / 'tests/test_native_auth.cjs')], env=env, check=True, capture_output=True)

    def test_unknown_result_retains_intent_without_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'intent.json'
            binding = {'backend':'synthetic', 'window_id':'1'}
            with patch.object(access, 'transport_identity', return_value=binding), \
                 patch.object(access, 'browser_lock') as lock, \
                 patch.object(access, 'evaluate', side_effect=RuntimeError('synthetic')) as run:
                lock.return_value.__enter__.return_value = None
                first = access.use_autofill('fixture_case', 'request-1', '123', output, 'TESTER')
                second = access.use_autofill('fixture_case', 'request-1', '123', output, 'TESTER')
            self.assertEqual(first['state'], 'auth_result_unknown')
            self.assertTrue(second['reused_existing_auth_intent'])
            self.assertEqual(run.call_count, 1)
            self.assertNotIn('password', json.dumps(first))

    def test_windows_submission_waits_through_cas_and_resumes_without_a_second_login(self):
        cas = {'state':'login_required', 'service_host':'cwzh.ustc.edu.cn',
               'username_ready':True, 'password_ready':False, 'login_verified':False}
        home = {'state':'finance_home', 'path':'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'}
        ready = {'state':'ready', 'login_verified':True}
        auth = {'case_id':'fixture_case', 'request_id':'req-1', 'tab_id':'123',
                'phase':'consumer_completed', 'state':'login_submitted', 'login_submitted':True}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'access.json'
            def dispatch(case_id, request_id, tab_id, output):
                output.write_text(json.dumps(auth))
                return auth
            args = ['ensure','--case-id','fixture_case','--tab-id','123','--request-id','req-1','--output',str(path)]
            with patch.object(sys,'platform','win32'), patch.object(access,'mac_native_enabled',return_value=False), \
                 patch.object(access,'tabs',return_value=['123']), patch.object(access,'browser_lock',side_effect=contextlib.nullcontext), \
                 patch.object(access,'snapshot',side_effect=[cas, cas, home, ready, ready]) as inspect, \
                 patch.object(access,'evaluate',return_value={'state':'finance_entry_opened'}) as navigate, \
                 patch.object(access.time,'sleep'), patch('finance_auth.use_credentials',side_effect=dispatch) as vault, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(access.main([*args,'--allow-credential-login']),0)
                self.assertEqual(access.main([*args,'--session-only']),0)
            self.assertEqual(inspect.call_count,5)
            self.assertEqual(vault.call_count,1)
            navigate.assert_called_once_with('123',access.FINANCE_ENTRY,stage='finance_entry')
            self.assertTrue(json.loads(path.read_text())['result']['login_verified'])

    def test_existing_unknown_autofill_never_falls_back_to_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'access.json'
            output.write_text('{}')
            output.with_name('access.autofill.json').write_text('{}')
            observed = {'state':'owner_login_required','username_ready':True,'password_ready':False}
            with patch.object(access, 'mac_native_enabled', return_value=True), \
                 patch.object(access, 'tabs', return_value=['123']), \
                 patch.object(access, 'browser_lock', side_effect=contextlib.nullcontext), \
                 patch.object(access, 'ensure', return_value=observed), \
                 patch.object(access, 'snapshot', return_value={'state':'login_required'}), \
                 patch('windows_finance_auth.configuration', return_value=({'username':'TESTER'}, 'sha')), \
                 patch('windows_finance_auth.use_credentials') as vault, \
                 patch.object(access, 'use_autofill', return_value={'state':'auth_result_unknown','login_submitted':None}) as autofill, \
                 contextlib.redirect_stdout(io.StringIO()):
                status = access.main(['ensure','--tab-id','123','--request-id','same-request',
                                      '--output',str(output),'--case-id','fixture_case','--allow-credential-login'])
            self.assertEqual(status, 2)
            autofill.assert_called_once()
            vault.assert_not_called()


if __name__ == '__main__':
    unittest.main()
