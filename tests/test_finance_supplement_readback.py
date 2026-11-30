"""非税凭据独立回读：原适配器或同一回读任务冻结的只读适配器均可；其他来源拒绝。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))

from finance_native_create import ref  # noqa: E402
from finance_supplement import readback_script_matches, script_text  # noqa: E402


class ReadbackAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root/'save').mkdir(); (root/'read').mkdir()
        original = root/'save'/'supplement-adapter.js'; original.write_text('function old(){}')
        self.c = {'case_id': 'x', 'adapter': ref(original), 'tab_id': '1'}
        self.saved = {'guid': 'g'}
        self.reader = root/'read'/'supplement-read-adapter.js'
        self.script = root/'read'/'output.js'

    def tearDown(self):
        self.tmp.cleanup()

    def envelope(self, c):
        self.script.write_text(script_text(c, 'reimbursementNonvatReadback', {'original_save': self.saved}))
        return {'script': str(self.script)}

    def test_original_adapter_accepted(self):
        self.assertTrue(readback_script_matches(self.c, self.envelope(self.c), self.saved))

    def test_frozen_read_adapter_in_same_job_accepted(self):
        self.reader.write_text('function current(){}')
        reader_c = {**self.c, 'adapter': ref(self.reader)}
        self.assertTrue(readback_script_matches(self.c, self.envelope(reader_c), self.saved))
        self.reader.write_text('function tampered(){}')
        self.assertFalse(readback_script_matches(self.c, {'script': str(self.script)}, self.saved))

    def test_adapter_from_elsewhere_rejected(self):
        other = Path(self.tmp.name)/'other.js'; other.write_text('function x(){}')
        self.assertFalse(readback_script_matches(self.c, self.envelope({**self.c, 'adapter': ref(other)}), self.saved))


class CreateReadAdapterTests(unittest.TestCase):
    def test_create_readback_accepts_original_or_job_frozen_reader(self):
        import json
        from finance_native_create import READ_ADAPTER, read_script_matches
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root/'create').mkdir(); (root/'resume').mkdir()
            original = root/'create'/'native-create-adapter.js'; original.write_text('function a(){}')
            c = {'case_id': 'x', 'adapter': ref(original), 'tab_id': '1'}
            extra = {'action': 'bill-read', 'domain': 'used_invoices', 'serial': '1'}
            def write(adapter):
                script = root/'resume'/'native-create-readback.js'
                config = {**c, 'adapter': ref(adapter), **extra}
                script.write_text('(async()=>{'+adapter.read_text()+';return await reimbursementBusinessApi('+json.dumps(config, ensure_ascii=False)+');})()')
                return script
            self.assertTrue(read_script_matches(c, write(original), 'reimbursementBusinessApi', extra))
            reader = root/'resume'/READ_ADAPTER; reader.write_text('function b(){}')
            self.assertTrue(read_script_matches(c, write(reader), 'reimbursementBusinessApi', extra))
            stray = root/'stray.js'; stray.write_text('function c(){}')
            self.assertFalse(read_script_matches(c, write(stray), 'reimbursementBusinessApi', extra))

if __name__ == '__main__':
    unittest.main()
