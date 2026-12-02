"""同一绑定供服务、安装与自检消费，避免各入口默认到不同资料根。"""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from assistant_api import AssistantService, APIError, atomic_json
from workspace_config import installation_config, resolve_material_roots, runtime_python


class WorkspaceConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        atomic_json(self.root / 'data/distribution.json', {})

    def test_existing_installation_is_shared_by_service_setup_and_installer(self):
        data = self.root / 'specific-materials'
        data.mkdir()
        config = installation_config(self.root, data_dir=data, profile_id='example')
        atomic_json(self.root / '.local/installation.json', config)
        self.assertEqual(AssistantService(self.root).material_roots, [data])
        self.assertEqual(resolve_material_roots(self.root, for_setup=True), [data])
        self.assertEqual(installation_config(self.root), config)

    def test_fresh_setup_requires_explicit_scope_and_overrides_are_deduplicated(self):
        self.assertEqual(AssistantService(self.root).material_roots, [self.root / 'materials'])
        with self.assertRaises(APIError):
            resolve_material_roots(self.root, for_setup=True)
        data = self.root / 'materials'
        data.mkdir()
        self.assertEqual(resolve_material_roots(self.root, [data, data], for_setup=True), [data])

    def test_wrong_binding_fails_consistently_without_reading_other_project(self):
        config = installation_config(self.root)
        config['tool_root'] = '/unrelated'
        atomic_json(self.root / '.local/installation.json', config)
        for action in (
            lambda: AssistantService(self.root),
            lambda: installation_config(self.root),
            lambda: resolve_material_roots(self.root, for_setup=True),
        ):
            with self.assertRaises(APIError):
                action()

    def test_dependency_probe_reads_versions_instead_of_install_marker(self):
        from setup_reimbursement_mcp import installed_versions

        python = self.root / 'python'
        python.touch()
        result = type('Result', (), {'returncode': 0, 'stdout': json.dumps({'mcp': None})})()
        with patch('setup_reimbursement_mcp.subprocess.run', return_value=result) as run:
            self.assertEqual(installed_versions(python, ['mcp']), {'mcp': None})
        self.assertIn('-I', run.call_args.args[0])
        self.assertEqual(runtime_python(self.root).parent.parent, self.root / '.local/mcp-venv')

    def test_nested_activity_tool_keeps_the_marked_material_scope(self):
        activity = self.root / '活动'
        activity.mkdir()
        (activity / '.activity-workspace-root').touch()
        tool = activity / '团学实务' / '报销'
        tool.mkdir(parents=True)
        self.assertEqual(resolve_material_roots(tool), [activity])
        self.assertEqual(AssistantService(tool).material_roots, [activity])
        explicit = activity / '本案'
        self.assertEqual(resolve_material_roots(tool, [explicit]), [explicit])

    def test_activity_marker_does_not_expand_portable_or_standalone_scope(self):
        (self.root / '.activity-workspace-root').touch()
        self.assertEqual(resolve_material_roots(self.root), [self.root / 'materials'])
        with self.assertRaises(APIError):
            resolve_material_roots(self.root, for_setup=True)
        isolated = self.root / '其他工具'
        isolated.mkdir()
        # 没有活动标记的独立检出仍沿用自己的父目录，不能猜测其他资料位置。
        (self.root / '.activity-workspace-root').unlink()
        self.assertEqual(resolve_material_roots(isolated), [self.root])


if __name__ == '__main__':
    unittest.main()
