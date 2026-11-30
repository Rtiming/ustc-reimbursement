"""离线检查留证、规范化和同一契约安全换版。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
import finance_page_contracts as contracts


class PageContractsTests(unittest.TestCase):
    def test_records_raw_change_and_only_repins_reviewed_current_field(self):
        with TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            for name in ('data','tools','.local'):
                (root/name).mkdir()
            for name in ('finance_account.js','finance_page_contract.js','finance_http.js'):
                (root/'tools'/name).write_text('')
            path=root/'data/finance_submission_contract.json'
            base={'winno':'41','inner_sha256':'a'*64,
                  'normalizers':{'inner_sha256':['sys_abc_account_v1']},'history':[]}
            path.write_text(json.dumps(base))
            source=b'<main>\n    <div id="sys_abc" style="display: none">\n      TEST123\n    </div>\n</main>'
            observed=contracts.normalized_sha(source,['sys_abc_account_v1'])
            item={'module':'submission','field':'inner_sha256','kind':'print','expected':'a'*64,
                  'actual':observed,'status':'changed','raw':source.decode(),'raw_sha256':contracts.sha256(source).hexdigest()}
            readback={'phase':'script_completed','result':{'ok':True,'expected_userid':'TEST123',
                      'system_write':False,'items':[item],'page':'https://cwzh.ustc.edu.cn/YBX/main.jsp'}}
            service=SimpleNamespace(root=root)
            with patch.object(contracts,'ROOT',root),patch.object(contracts,'run_browser',return_value=readback):
                report=contracts.check(service,None,'9','TEST123','submission')
                field=report['modules'][0]['fields'][0]
                self.assertEqual(Path(field['evidence']).read_bytes(),source)
                self.assertNotIn('raw',field)
                with self.assertRaises(ValueError):
                    contracts.repin(service,'submission',report['check_id'],'inner_sha256','写法变化','')
                evidence=Path(field['evidence'])
                evidence.write_bytes(source+b' ')
                with self.assertRaisesRegex(ValueError,'SHA'):
                    contracts.repin(service,'submission',report['check_id'],'inner_sha256','写法变化','已经逐字节核对')
                evidence.write_bytes(source)
                result=contracts.repin(service,'submission',report['check_id'],'inner_sha256','写法变化','已经逐字节核对')
                self.assertEqual(result['sha256'],observed)
                self.assertEqual(contracts.read(path)['history'][0]['previous_sha256'],'a'*64)
                with self.assertRaisesRegex(ValueError,'重新检查'):
                    contracts.repin(service,'submission',report['check_id'],'inner_sha256','写法变化','已经逐字节核对')

    def test_account_only_normalization(self):
        first=b'    <div id="sys_abc" style="display: none">\r\n      TEST123\r\n    </div>\r\n'
        rule=['sys_abc_account_v1']
        self.assertEqual(contracts.normalized_sha(first,rule),
                         contracts.normalized_sha(first.replace(b'TEST123',b'TEST456'),rule))
        self.assertNotEqual(contracts.normalized_sha(first+b' ',rule),contracts.normalized_sha(first,rule))
        for broken in (first+first,first.replace(b'      ',b'     ')):
            with self.assertRaises(ValueError):
                contracts.normalized_sha(broken,rule)
