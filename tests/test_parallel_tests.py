"""并行Python单测与Node合同运行器的隔离、异常与汇总测试。"""

import contextlib
import io
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import check_project
import parallel_tests


class ParallelTestsRunnerTests(unittest.TestCase):
    def test_python_parallel_handles_noisy_stdout_and_reports_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            tests = Path(temp) / 'tests'
            tests.mkdir()
            for idx in range(4):
                (tests / f'test_ok_{idx}.py').write_text(
                    'import sys, unittest\n'
                    'class T(unittest.TestCase):\n'
                    f'    def test_pass(self):\n'
                    f'        sys.stdout.write("noisy line without newline {idx}")\n'
                    f'        sys.stdout.flush()\n'
                    f'        self.assertEqual({idx} + 1, {idx + 1})\n',
                    encoding='utf-8',
                )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = parallel_tests.run_python_suite(tests, workers=2)
            text = out.getvalue()
            self.assertEqual(code, 0, text)
            self.assertIn('Ran 4 tests', text)
            self.assertIn('modules=4, workers=2', text)
            self.assertIn('\nOK', text)

    def test_python_parallel_reports_failure_import_error_and_worker_crash(self):
        with tempfile.TemporaryDirectory() as temp:
            tests = Path(temp) / 'tests'
            tests.mkdir()
            (tests / 'test_good.py').write_text(
                'import unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_ok(self): self.assertTrue(True)\n',
                encoding='utf-8',
            )
            (tests / 'test_fail.py').write_text(
                'import unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_bad(self): self.assertEqual(1, 2)\n',
                encoding='utf-8',
            )
            (tests / 'test_broken_import.py').write_text(
                'import non_existent_module_for_parallel_test_xyz\n',
                encoding='utf-8',
            )
            (tests / 'test_crash.py').write_text(
                'import os, unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_boom(self): os._exit(3)\n',
                encoding='utf-8',
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = parallel_tests.run_python_suite(tests, workers=2)
            text = out.getvalue()
            self.assertEqual(code, 1, text)
            self.assertIn('FAILED MODULE: test_fail', text)
            self.assertIn('FAILED MODULE: test_broken_import', text)
            self.assertIn('FAILED MODULE: test_crash', text)
            self.assertIn('Worker terminated while running test_crash', text)
            self.assertIn('FAILED (', text)

    @unittest.skipUnless(shutil.which('node'), '需要node')
    def test_node_parallel_passes_and_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a = root / 'test_a.cjs'
            b = root / 'test_b.cjs'
            a.write_text('console.log("ok-a");\n', encoding='utf-8')
            b.write_text('console.error("boom-b"); process.exit(2);\n', encoding='utf-8')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ok_code = parallel_tests.run_node_suite([a], workers=2)
            self.assertEqual(ok_code, 0, out.getvalue())
            self.assertIn('PASS test_a', out.getvalue())

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                fail_code = parallel_tests.run_node_suite([a, b], workers=2)
            self.assertEqual(fail_code, 1, out2.getvalue())
            self.assertIn('FAILED NODE CONTRACT: test_b', out2.getvalue())
            self.assertIn('boom-b', out2.getvalue())

    def test_check_project_worker_count_validation(self):
        import argparse
        for bad in ('0', '-1', '33', 'abc'):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                check_project.worker_count(bad)
        self.assertEqual(check_project.worker_count('8'), 8)

    def test_ci_public_verify_install_ocr_smoke_schema(self):
        import json
        import ci_public
        with tempfile.TemporaryDirectory() as temp:
            pkg = Path(temp)
            smoke = pkg / '.local/self-checks/20261202T120000Z/smoke.json'
            smoke.parent.mkdir(parents=True)
            smoke.write_text(json.dumps({
                'ok': True,
                'mcp': {'ok': True, 'protocol': 'stdio', 'tools_discovered': 77},
                'materials': {'tested': True, 'original_count': 1},
                'ocr': {'tested': True, 'expected_tokens_found': True},
            }), encoding='utf-8')
            self.assertEqual(ci_public._verify_install_ocr_smoke(pkg), smoke)
            smoke.write_text(json.dumps({
                'ok': True,
                'mcp': {'tested': False},
                'materials': {'tested': True},
                'ocr': {'tested': True, 'expected_tokens_found': True},
            }), encoding='utf-8')
            with self.assertRaises(ValueError):
                ci_public._verify_install_ocr_smoke(pkg)


if __name__ == '__main__':
    unittest.main()
