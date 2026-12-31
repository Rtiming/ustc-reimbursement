"""实际Windows .lnk创建、只读核验及用户原入口保护；不启动浏览器。"""
import os
import shutil
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from desktop_entry import install,shell


@unittest.skipUnless(os.name=='nt','Windows快捷方式实测')
class DesktopEntryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)/'中文 工具';self.desktop=Path(temp.name)/'桌面'
        (self.root/'.local/mcp-venv/Scripts').mkdir(parents=True);(self.root/'tools').mkdir();self.desktop.mkdir()
        shutil.copyfile(sys.executable,self.root/'.local/mcp-venv/Scripts/pythonw.exe')
        (self.root/'tools/operator_workbench.py').write_text('# synthetic',encoding='utf-8')

    def test_actual_link_readback_repeat_and_missing_repair(self):
        first=install(self.root,desktop_dir=self.desktop);second=install(self.root,check_only=True)
        self.assertEqual(first['sha256'],second['sha256']);self.assertFalse(first['browser_started'])
        self.assertIn('中文 工具',second['target']);self.assertIn('--open',second['arguments'])
        Path(first['path']).unlink()
        with self.assertRaises(ValueError):install(self.root,check_only=True)
        restored=install(self.root);self.assertEqual(restored['path'],first['path'])

    def test_local_shortcut_survives_check_and_repair_without_system_desktop(self):
        from unittest.mock import patch
        actions = []
        def isolated_shell(root, spec):
            actions.append(spec["action"])
            self.assertNotEqual(spec["action"], "desktop")
            return shell(root, spec)
        with patch("desktop_entry.shell", side_effect=isolated_shell):
            first = install(self.root, local_shortcut=True)
            target = Path(first["path"])
            self.assertEqual(target.parent, self.root.resolve()/".local/client-configs")
            self.assertTrue(target.is_file())
            self.assertEqual(install(self.root, check_only=True)["sha256"], first["sha256"])
            target.unlink()
            with self.assertRaisesRegex(ValueError, "缺失"):
                install(self.root, check_only=True, local_shortcut=True)
            self.assertFalse(target.exists())
            self.assertEqual(install(self.root)["path"], first["path"])
            self.assertEqual(actions.count("create"), 2)

    def test_local_shortcut_does_not_follow_external_receipt(self):
        from unittest.mock import patch
        first = install(self.root, desktop_dir=self.desktop)
        target = Path(first["path"])
        before = target.read_bytes()
        with patch("desktop_entry.shell", side_effect=AssertionError("must not create or inspect")):
            with self.assertRaisesRegex(ValueError, "已有入口"):
                install(self.root, local_shortcut=True)
        self.assertEqual(target.read_bytes(), before)

    def test_foreign_shortcut_is_preserved(self):
        foreign=self.desktop/'报销工作台.lnk'
        shell(self.root,{'action':'create','path':str(foreign),'target':str(self.root/'.local/mcp-venv/Scripts/pythonw.exe'),
                         'arguments':'--foreign','working_directory':str(self.root),'description':'Another user tool'})
        before=foreign.read_bytes();made=install(self.root,desktop_dir=self.desktop)
        self.assertNotEqual(made['path'],str(foreign));self.assertEqual(foreign.read_bytes(),before)


if __name__=='__main__':unittest.main()
