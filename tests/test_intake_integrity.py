"""收件完整性。仅使用临时目录和合成字节，不访问任何归档节点。"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from flow_ledger import intake
from flow_ledger.store import FlowError


def item(name, data):
    return dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data), subject=name,
                sender='合成', storage_path=name + '.csv', sent_at='', observation_id=name)


class IntakeIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.batch = Path(tmp.name) / '批次'
        self.config = {'archive': {'host': 'example.invalid', 'root': '/sample'}}
        self.entry = item('账单', b'one')
        self.folder = self.batch / '邮件附件'
        self.target = self.folder / ('账单_' + self.entry['sha256'][:8] + '.csv')
        self.manifest = self.batch / '清单.json'

    def test_existing_other_file_is_kept(self):
        self.folder.mkdir(parents=True)
        self.target.write_bytes(b'unrelated')
        with patch.object(intake.subprocess, 'run') as transfer, self.assertRaisesRegex(FlowError, '保留现场'):
            intake.mail_fetch(self.config, self.batch, [self.entry], apply=True)
        transfer.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b'unrelated')
        self.assertFalse(self.manifest.exists())

    def test_interruption_and_unchanged_retry(self):
        other = item('次单', b'two')

        def transfer(cmd, **kwargs):
            stage = Path(cmd[-1])
            self.assertEqual(stage.suffix, '.part')
            stage.write_bytes(b'one' if cmd[-2].endswith('账单.csv') else b'partial')
            return subprocess.CompletedProcess(cmd, 0)

        rows = [self.entry, self.entry, other]
        with patch.object(intake.subprocess, 'run', side_effect=transfer) as run:
            preview = intake.mail_fetch(self.config, self.batch, rows)
            self.assertEqual(preview['new'], 2)
            self.assertFalse(self.batch.exists())
            run.assert_not_called()
            with self.assertRaisesRegex(FlowError, '临时副本摘要不符'):
                intake.mail_fetch(self.config, self.batch, rows, apply=True)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(list(self.folder.iterdir()), [self.target])
            self.assertEqual(intake.batch_files(self.batch), [self.target])
            self.assertFalse(self.target.stat().st_mode & 0o222)
            self.assertEqual(self.target.read_bytes(), b'one')
            self.assertEqual(len(json.loads(self.manifest.read_text(encoding='utf-8'))['files']), 1)
            self.assertEqual(intake.mail_fetch(self.config, self.batch, rows)['new'], 1)
            self.assertEqual(intake.mail_fetch(self.config, self.batch, [self.entry], apply=True)['new'], 0)
            self.assertEqual(run.call_count, 2)

    def test_transport_failure_never_publishes_partial_file(self):
        def fail(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b'partial')
            return subprocess.CompletedProcess(cmd, 1, stderr='interrupted')

        with patch.object(intake.subprocess, 'run', side_effect=fail), self.assertRaises(FlowError):
            intake.mail_fetch(self.config, self.batch, [self.entry], apply=True)
        self.assertFalse(self.manifest.exists())
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_legacy_path_and_modified_original(self):
        self.folder.mkdir(parents=True)
        self.target.write_bytes(b'one')
        intake.register(self.batch, [self.target], '合成')
        data = json.loads(self.manifest.read_text(encoding='utf-8'))
        entry = data['files'][0]
        entry['file'] = entry['file'].replace('/', '\\')
        entry['imported'] = True
        self.manifest.write_text(json.dumps(data), encoding='utf-8')
        before = self.manifest.read_bytes()
        previous = {self.entry['sha256']}
        self.assertEqual(intake.status(self.batch, previous)['by_status'], {'已导入': 1})
        self.assertEqual(self.manifest.read_bytes(), before)
        self.target.chmod(0o600)
        self.target.write_bytes(b'changed')
        status = intake.status(self.batch, previous, write=True)
        self.assertEqual(status['by_status'], {'原件摘要变化': 1})
        self.assertEqual(status['pending'], [self.target.relative_to(self.batch).as_posix()])
        self.assertNotIn('imported', json.loads(self.manifest.read_text(encoding='utf-8'))['files'][0])
        with self.assertRaisesRegex(FlowError, '批次未导入'):
            intake.batch_files(self.batch)
        self.target.unlink()
        self.assertEqual(intake.status(self.batch, previous)['by_status'], {'原件不见了': 1})


if __name__ == '__main__':
    unittest.main()
