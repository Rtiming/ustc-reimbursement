"""Dependency gate checks use synthetic reports and no network."""

import copy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import audit_locked_dependencies as audit


class DependencyAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'tools').mkdir()
        self.now = audit.EXPIRES - timedelta(days=1)
        pins = [('Demo_Pkg', '2.0'), ('Pillow', '13.0.0'), ('ocr', '3.1')]
        for name, (package, version) in zip(audit.LOCKS, pins):
            (self.root / name).write_text(f'{package}=={version}\n', encoding='utf-8')
        self.rows = [{'name': 'demo-pkg', 'version': '2.0', 'vulns': []},
                     {'name': 'pillow', 'version': '13.0.0', 'vulns': []},
                     {'name': 'ocr', 'version': '3.1', 'vulns': []}]
        self.issue = {'id': 'CVE-2026-137940', 'aliases': [audit.ADVISORY], 'fix_versions': []}
        self.rows[1]['vulns'].append(self.issue)
        check = patch.object(audit, 'latest_pillow', return_value='13.0.0')
        self.latest = check.start()
        self.addCleanup(check.stop)

    def evaluate(self, rows=None, code=1):
        return audit.evaluate(self.root, {'dependencies': self.rows if rows is None else rows}, code, self.now)

    def test_only_known_finding_is_visible_as_warning(self):
        (self.root / 'tools/image.py').write_text('from PIL import Image, ImageOps\n')
        self.assertIn(audit.ADVISORY, self.evaluate())
        self.latest.assert_called_once_with()

    def test_clean_audit_needs_no_exception_or_release_lookup(self):
        self.rows[1]['vulns'].clear()
        self.assertEqual(self.evaluate(code=0), '')
        self.latest.assert_not_called()
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_partial_skipped_changed_or_duplicate_results_fail(self):
        for rows in ([], self.rows[1:], self.rows + self.rows[:1],
                     [{**self.rows[0], 'skip_reason': 'missing'}, *self.rows[1:]],
                     [{**self.rows[0], 'version': '3'}, *self.rows[1:]]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.evaluate(rows)
        for code in [0, 2]:
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.evaluate(code=code)

    def test_other_version_package_issue_or_fix_blocks(self):
        for change in ({'id': 'another'}, {'aliases': ['unknown']}, {'fix_versions': ['13.1.0']}):
            rows = copy.deepcopy(self.rows)
            rows[1]['vulns'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.evaluate(rows)
        self.rows[0]['vulns'].append(self.issue)
        with self.assertRaises(ValueError):
            self.evaluate()
        self.rows[1]['vulns'].clear()
        with self.assertRaises(ValueError):
            self.evaluate()
        self.rows[1]['vulns'].append(self.rows[0]['vulns'].pop())
        (self.root / audit.LOCKS[1]).write_text('Pillow==13.1.0\n')
        self.rows[1]['version'] = '13.1.0'
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_release_lookup_failure_new_release_and_deadline_block(self):
        self.latest.return_value = '13.1.0'
        with self.assertRaises(ValueError):
            self.evaluate()
        self.latest.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            self.evaluate()
        self.latest.side_effect = None
        self.latest.return_value = '13.0.0'
        self.now = audit.EXPIRES
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_imagemath_in_application_or_worker_blocks(self):
        nested = self.root / 'tools' / 'nested'
        nested.mkdir()
        for path in (self.root / 'assistant.py', nested / 'worker.py'):
            for source in ('from PIL import ImageMath as math', 'import PIL._imagingmath',
                           'from PIL import *', 'worker = "import PIL.ImageMath"'):
                path.write_text(source, encoding='utf-8')
                with self.subTest(source=source, path=path), self.assertRaisesRegex(ValueError, 'ImageMath'):
                    self.evaluate()
            path.unlink()

    def test_blocked_audit_keeps_original_json_and_all_locks(self):
        self.issue['id'] = 'other'
        raw = json.dumps({'dependencies': self.rows}).encode()
        result = subprocess.CompletedProcess([], 1, stdout=raw)
        with patch.object(audit, 'ROOT', self.root), patch.object(audit.subprocess, 'run', return_value=result) as run:
            with self.assertRaises(ValueError):
                audit.main()
        command = run.call_args.args[0]
        self.assertEqual([command[i+1] for i, v in enumerate(command) if v == '-r'], list(audit.LOCKS))
        self.assertIn('--strict', command)
        self.assertNotIn('--ignore-vuln', command)
        self.assertEqual((self.root / 'dependency-audit.json').read_bytes(), raw)
