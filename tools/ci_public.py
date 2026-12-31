#!/usr/bin/env python3
"""CI复用实际安装器验收发行ZIP，输入仅为合成资料。"""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

from build_distribution import build


def _verify_install_ocr_smoke(package):
    receipts = sorted((package / '.local/self-checks').glob('*/smoke.json'))
    if not receipts:
        raise ValueError('install-ocr未生成smoke.json回执')
    for path in reversed(receipts):
        data = json.loads(path.read_text(encoding='utf-8'))
        mcp = data.get('mcp') or {}
        if (
            data.get('ok') is True
            and mcp.get('ok') is True
            and mcp.get('protocol') == 'stdio'
            and (data.get('materials') or {}).get('tested') is True
            and (data.get('ocr') or {}).get('tested') is True
            and (data.get('ocr') or {}).get('expected_tokens_found') is True
        ):
            return path
    raise ValueError('install-ocr的smoke.json缺少完整MCP/材料/OCR演练通过回执')


def main():
    root = Path(__file__).resolve().parents[1]
    work = root / '.local/public-ci'
    work.mkdir(parents=True, exist_ok=False)
    reports = work / 'reports'
    reports.mkdir()
    receipt = build(work / 'release', execute=True, root=root)
    extracted = work / '新用户 with spaces'
    with zipfile.ZipFile(receipt['archive']) as archive:
        archive.extractall(extracted)
    package = extracted / 'ustc-reimbursement'
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    python = package / '.local/mcp-venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    install = (['cmd.exe', '/d', '/c', r'.\install.cmd']
               if os.name == 'nt' else ['sh', str(package / 'install.sh')])
    update = (['cmd.exe', '/d', '/c', r'.\update.cmd']
              if os.name == 'nt' else ['sh', str(package / 'update.sh')])
    shortcut = ['--local-shortcut'] if os.name == 'nt' else []
    deployment = reports / 'deployment.json'
    deployment.write_text(json.dumps({'schema': 'ustc-deployment-v1',
        'data_dir': str(package / '材料 with spaces'), 'profile_id': 'deployment_ci',
        'title': 'Portable acceptance', 'mode': 'student_activity', 'with_ocr': True}, ensure_ascii=False), encoding='utf-8')
    steps = []
    result = {'ok': False, 'steps': steps, 'browser_actions_executed': False,
              'archive_sha256': receipt['archive_sha256'], 'platform': platform.system(), 'machine': platform.machine()}
    try:
        contracts = [str(path.relative_to(package))
                     for path in sorted((package / 'tests').glob('test_*'))
                     if path.suffix in {'.cjs', '.mjs'}]
        commands = [
            ('deployment-plan', [sys.executable, '-B', '-X', 'utf8', '-I', 'tools/portable_install.py', '--config', str(deployment), '--plan', *shortcut]),
            ('install-ocr', install + ['--config', str(deployment), *shortcut]),
            ('offline-check', install + ['--config', str(deployment), '--check', *shortcut]),
            ('update-launcher', update + ['--help']),
            ('regression', [str(python), 'tools/parallel_tests.py', 'python', '--start-dir', 'tests', '--pattern', 'test_*.py']),
            # 每个已打包原生合同在三系统并行执行，不能只抽查桥和打印。
            ('native-contracts', [str(python), 'tools/parallel_tests.py', 'node', *contracts]),
        ]
        for name, command in commands:
            t0 = time.monotonic()
            print('Running ' + name, flush=True)
            with (reports / (name + '.log')).open('w', encoding='utf-8') as log:
                process = subprocess.run(command, cwd=package, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=900)
            elapsed = round(time.monotonic() - t0, 2)
            print(f'Finished {name} (exit={process.returncode}, {elapsed}s)', flush=True)
            steps.append({'name': name, 'returncode': process.returncode, 'elapsed_seconds': elapsed})
            if name == 'deployment-plan' and (package / '.local').exists():
                raise ValueError('只读部署计划创建了安装状态')
            if process.returncode:
                print((reports / (name + '.log')).read_text(encoding='utf-8')[-16000:])
                return 1
            if name in ('install-ocr', 'offline-check') and os.name == 'nt':
                folder = package.resolve() / '.local/client-configs'
                record = json.loads((folder / 'desktop-shortcut.json').read_text(encoding='utf-8'))
                link = Path(record['path'])
                if link.resolve().parent != folder or not link.is_file() or link.suffix.lower() != '.lnk':
                    raise ValueError('演练未在当前包内核实快捷方式')
                result['shortcut_isolated'] = True
            if name == 'install-ocr':
                verified_smoke = _verify_install_ocr_smoke(package)
                shutil.copy2(verified_smoke, reports / 'smoke.json')
        result['ok'] = True
        return 0
    finally:
        for path in (package / '.local/self-checks').glob('*/result.json'):
            shutil.copy2(path, reports / ('self-check-' + path.parent.name + '.json'))
        for path in (package / '.local/self-checks').glob('*/smoke.json'):
            shutil.copy2(path, reports / ('smoke-' + path.parent.name + '.json'))
        for path in (package / '.local/self-checks').glob('*/smoke.log'):
            shutil.copy2(path, reports / ('smoke-' + path.parent.name + '.log'))
        for path in (package / '.local/self-checks').glob('*/install.log'):
            shutil.copy2(path, reports / ('dependencies-' + path.parent.name + '.log'))
        (reports / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    raise SystemExit(main())
