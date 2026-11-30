"""双账号切换只修改案件账号ID，保留冻结意图和旧配置。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'tools'),str(ROOT)]
from assistant_api import AssistantService, atomic_json, read_json
from finance_account import AccountContext, configured_account, select_reusable


class AccountTests(unittest.TestCase):
    def test_only_case_account_id_changes_between_real_business_preparations(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            service=AssistantService(root,[root])
            service.new_case('two_accounts')
            _, paths=service.resolve('two_accounts')
            case=read_json(paths['case'])
            form_before=paths['form'].read_bytes()
            (root/'data').mkdir()
            atomic_json(root/'data/finance_access.json',{'accounts':{'first':{'userid':'TEST001'},
                'second':{'userid':'TEST002'}},'default_account_id':'first'})
            frozen=[]
            for key, userid in [('first','TEST001'),('second','TEST002')]:
                atomic_json(paths['case'],{**case,'account_id':key})
                folder=root/key
                folder.mkdir()
                request={'operation':'business','case_id':'two_accounts','request_id':key,'execute':False,
                         'parameters':{'action':'bills-list','tab_id':'7'}}
                args=service.command(request,folder)
                script=Path(next(arg for arg in args if str(arg).endswith('.js')))
                self.assertIn(userid,script.read_text())
                frozen.append((script,script.read_bytes(),request))
            self.assertEqual(paths['form'].read_bytes(),form_before)
            self.assertTrue(all(path.read_bytes()==content for path,content,_ in frozen))
            with self.assertRaisesRegex(ValueError,'账号'):
                service.command(frozen[0][2],root/'first')
            conflict={'operation':'business','case_id':'two_accounts','request_id':'wrong','execute':False,
                      'parameters':{'action':'bills-list','tab_id':'7','expected_userid':'TEST001'}}
            with self.assertRaisesRegex(ValueError,'账号'):
                service.command(conflict,root/'second')

    def test_official_dispatch_allows_only_registered_portal_and_silent_navigation(self):
        from finance_transport_policy import check_dispatch
        from assistant_api import APIError
        with TemporaryDirectory() as directory:
            root = Path(directory)
            service = AssistantService(root, [root])
            service.new_case('portal_fixture')
            parameters = {'action':'portal', 'tab_id':'123', 'entry':'项目查询',
                          'silent':True, 'expected_userid':'TEST001'}
            request = {'operation':'access', 'case_id':'portal_fixture', 'parameters':parameters,
                       'execute':True, 'request_id':'portal-contract-test'}
            check_dispatch(request)
            command = service.command(request, root)
            self.assertEqual(command[2], 'portal')
            self.assertEqual(command[command.index('--expected-userid')+1], 'TEST001')
            with self.assertRaisesRegex(ValueError, '本案未登记登录账号'):
                service.command({**request, 'parameters':{k:v for k,v in parameters.items()
                                                          if k!='expected_userid'}}, root)
            self.assertIn('--execute', command)
            self.assertNotIn('--execute', service.command({**request, 'execute':False}, root))
            with self.assertRaisesRegex(ValueError, '尚不可用'):
                service.command({**request, 'parameters':{**parameters, 'entry':'差旅平台'}}, root)
            with self.assertRaises(APIError):
                service.command({**request, 'parameters':{**parameters, 'silent':False}}, root)

    def test_legacy_account_and_reuse_selection(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'data').mkdir()
            path=root/'data/finance_access.json'
            path.write_text(json.dumps({'username':'TEST003','credential_reference':'reference'}))
            legacy=configured_account(root)
            self.assertFalse(legacy.modern)
            self.assertEqual(legacy.userid,'TEST003')
        account=AccountContext('first','TEST001',sessions=({'device':'mac-mini','tab_id':'7'},))
        tabs=[{'userid':'TEST002','device':'mac-mini','tab_id':'3','reusable':True},
              {'userid':'TEST001','device':'mac-mini','tab_id':'4','reusable':False},
              {'userid':'TEST001','device':'mac-mini','tab_id':'6','reusable':True},
              {'userid':'TEST001','device':'mac-mini','tab_id':'7','reusable':True}]
        self.assertEqual(select_reusable(tabs,account)['tab_id'],'7')
        self.assertIsNone(select_reusable(tabs[:2],account))
