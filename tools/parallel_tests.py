#!/usr/bin/env python3
"""标准库并行测试运行器：支持Python unittest按模块调度与Node合同并行执行。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
import uuid


def default_workers(limit=8):
    return max(1, min(os.cpu_count() or 2, limit))


def discover_python_modules(start_dir, pattern='test_*.py', explicit=None):
    root = Path(start_dir).resolve()
    if explicit:
        modules = list(dict.fromkeys(explicit))
    else:
        modules = sorted(p.stem for p in root.glob(pattern) if p.is_file())
    if not modules:
        raise ValueError(f'未发现任何Python测试模块：{root} ({pattern})')

    def size_key(name):
        path = root / f'{name}.py'
        try:
            return (-path.stat().st_size, name)
        except OSError:
            return (0, name)

    return sorted(modules, key=size_key)


def _python_worker(start_dir, work_dir, sentinel):
    start = str(Path(start_dir).resolve())
    if start not in sys.path:
        sys.path.insert(0, start)
    tools_dir = str((Path(start_dir).resolve().parent / 'tools').resolve())
    if Path(tools_dir).is_dir() and tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    proto = sys.__stdout__
    work = Path(work_dir)
    loader = unittest.defaultTestLoader
    for raw in sys.stdin:
        module = raw.strip()
        if not module:
            continue
        t0 = time.monotonic()
        buf = io.StringIO()
        tests_run = 0
        skipped = 0
        failures = 0
        errors = 0
        expected_failures = 0
        unexpected_successes = 0
        ok = False
        try:
            suite = loader.loadTestsFromName(module)
            runner = unittest.TextTestRunner(stream=buf, verbosity=1)
            result = runner.run(suite)
            tests_run = result.testsRun
            skipped = len(result.skipped)
            failures = len(result.failures)
            errors = len(result.errors)
            expected_failures = len(result.expectedFailures)
            unexpected_successes = len(result.unexpectedSuccesses)
            ok = result.wasSuccessful()
        except Exception:
            errors = 1
            buf.write(f'ERROR loading {module}:\n{traceback.format_exc()}\n')
        elapsed = round(time.monotonic() - t0, 4)
        record = {
            'module': module,
            'ok': ok,
            'tests_run': tests_run,
            'skipped': skipped,
            'failures': failures,
            'errors': errors,
            'expected_failures': expected_failures,
            'unexpected_successes': unexpected_successes,
            'elapsed_seconds': elapsed,
            'output': buf.getvalue() if not ok else '',
        }
        (work / f'{module}.json').write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        proto.write(f'\n{sentinel} {module}\n')
        proto.flush()
    return 0


def run_python_suite(start_dir, *, pattern='test_*.py', modules=None, workers=None):
    selected = discover_python_modules(start_dir, pattern=pattern, explicit=modules)
    worker_count = min(max(1, workers or default_workers()), len(selected))
    start_time = time.monotonic()
    if worker_count == 1:
        cmd = [sys.executable, '-m', 'unittest']
        if modules:
            cmd.extend(selected)
        else:
            cmd.extend(['discover', '-s', str(start_dir), '-p', pattern])
        env = dict(os.environ)
        env['PYTHONPATH'] = str(Path(start_dir).resolve()) + os.pathsep + env.get('PYTHONPATH', '')
        proc = subprocess.run(cmd, env=env)
        return proc.returncode

    sentinel = '__PTDONE_' + uuid.uuid4().hex + '__'
    work_queue = queue.Queue()
    for mod in selected:
        work_queue.put(mod)

    results = {}
    lock = threading.Lock()
    script = str(Path(__file__).resolve())
    env = dict(os.environ)
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONPATH'] = str(Path(start_dir).resolve()) + os.pathsep + env.get('PYTHONPATH', '')

    with tempfile.TemporaryDirectory(prefix='parallel-unittest-') as temp:
        work = Path(temp)

        def spawn_worker():
            return subprocess.Popen(
                [sys.executable, script, '_python-worker',
                 '--start-dir', str(Path(start_dir).resolve()),
                 '--work-dir', str(work),
                 '--sentinel', sentinel],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                env=env,
            )

        def close_worker(proc):
            if proc is None:
                return
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        def worker_loop():
            proc = spawn_worker()
            try:
                while True:
                    try:
                        mod = work_queue.get_nowait()
                    except queue.Empty:
                        break
                    if proc.poll() is not None:
                        close_worker(proc)
                        proc = spawn_worker()
                    try:
                        proc.stdin.write(mod + '\n')
                        proc.stdin.flush()
                    except OSError:
                        close_worker(proc)
                        proc = spawn_worker()
                        proc.stdin.write(mod + '\n')
                        proc.stdin.flush()
                    expected_prefix = sentinel + ' ' + mod
                    stray = []
                    matched = False
                    for line in proc.stdout:
                        if line.strip() == expected_prefix:
                            matched = True
                            break
                        if len(stray) < 80:
                            stray.append(line)
                    result_file = work / f'{mod}.json'
                    if matched and result_file.is_file():
                        data = json.loads(result_file.read_text(encoding='utf-8'))
                    else:
                        code = proc.wait(timeout=5)
                        close_worker(proc)
                        data = {
                            'module': mod,
                            'ok': False,
                            'tests_run': 0,
                            'skipped': 0,
                            'failures': 0,
                            'errors': 1,
                            'expected_failures': 0,
                            'unexpected_successes': 0,
                            'elapsed_seconds': 0.0,
                            'output': f'Worker terminated while running {mod} (exit={code}):\n' + ''.join(stray),
                        }
                        proc = spawn_worker()
                    with lock:
                        results[mod] = data
            finally:
                close_worker(proc)

        threads = [threading.Thread(target=worker_loop, daemon=True) for _ in range(worker_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    elapsed = time.monotonic() - start_time
    total_tests = sum(r['tests_run'] for r in results.values())
    total_skipped = sum(r['skipped'] for r in results.values())
    total_failures = sum(r['failures'] for r in results.values())
    total_errors = sum(r['errors'] for r in results.values())
    total_xfail = sum(r['expected_failures'] for r in results.values())
    total_xpass = sum(r['unexpected_successes'] for r in results.values())
    missing = [m for m in selected if m not in results]
    failed_modules = [m for m in sorted(results) if not results[m]['ok']]

    for mod in failed_modules:
        print('=' * 70)
        print(f'FAILED MODULE: {mod}')
        print(results[mod]['output'].rstrip())
    for mod in missing:
        print(f'MISSING MODULE RESULT: {mod}')

    print(f'Ran {total_tests} tests in {elapsed:.3f}s (modules={len(selected)}, workers={worker_count})')
    ok = not failed_modules and not missing
    details = []
    if total_failures:
        details.append(f'failures={total_failures}')
    if total_errors:
        details.append(f'errors={total_errors}')
    if missing:
        details.append(f'missing={len(missing)}')
    if total_skipped:
        details.append(f'skipped={total_skipped}')
    if total_xfail:
        details.append(f'expected failures={total_xfail}')
    if total_xpass:
        details.append(f'unexpected successes={total_xpass}')
    suffix = f' ({", ".join(details)})' if details else ''
    print(('OK' if ok else 'FAILED') + suffix)
    return 0 if ok else 1


def run_node_suite(files, *, node=None, workers=None, cwd=None):
    scripts = [Path(f) for f in files]
    if not scripts:
        raise ValueError('未提供任何Node测试文件')
    node_exe = node or shutil.which('node') or 'node'
    worker_count = min(max(1, workers or default_workers()), len(scripts))
    start_time = time.monotonic()

    def run_one(path):
        t0 = time.monotonic()
        proc = subprocess.run(
            [node_exe, str(path)],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        return {
            'name': path.stem,
            'path': str(path),
            'returncode': proc.returncode,
            'elapsed_seconds': round(time.monotonic() - t0, 4),
            'output': (proc.stdout or '') + (proc.stderr or ''),
        }

    def size_key(path):
        try:
            return (-path.stat().st_size, str(path))
        except OSError:
            return (0, str(path))

    scheduled = sorted(scripts, key=size_key)
    records = {}
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {pool.submit(run_one, p): p for p in scheduled}
        for future in as_completed(future_map):
            rec = future.result()
            records[rec['path']] = rec

    ordered = [records[str(p)] for p in scripts]
    failed = [r for r in ordered if r['returncode'] != 0]
    elapsed = time.monotonic() - start_time
    for rec in ordered:
        status = 'PASS' if rec['returncode'] == 0 else f'FAIL({rec["returncode"]})'
        print(f'{status} {rec["name"]} ({rec["elapsed_seconds"]:.2f}s)')
    for rec in failed:
        print('=' * 70)
        print(f'FAILED NODE CONTRACT: {rec["name"]} (exit={rec["returncode"]})')
        print(rec['output'].rstrip())
    print(f'Ran {len(ordered)} node contract tests in {elapsed:.3f}s (workers={worker_count})')
    print('OK' if not failed else f'FAILED (failed={len(failed)})')
    return 0 if not failed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)

    py = sub.add_parser('python', help='按模块并行运行unittest')
    py.add_argument('--start-dir', default='tests')
    py.add_argument('--pattern', default='test_*.py')
    py.add_argument('--workers', type=int, default=None)
    py.add_argument('modules', nargs='*')

    nd = sub.add_parser('node', help='并行运行Node合同测试')
    nd.add_argument('--node', default=None)
    nd.add_argument('--workers', type=int, default=None)
    nd.add_argument('files', nargs='+')

    wk = sub.add_parser('_python-worker')
    wk.add_argument('--start-dir', required=True)
    wk.add_argument('--work-dir', required=True)
    wk.add_argument('--sentinel', required=True)

    args = parser.parse_args(argv)
    if args.mode == '_python-worker':
        return _python_worker(args.start_dir, args.work_dir, args.sentinel)
    if args.mode == 'python':
        return run_python_suite(args.start_dir, pattern=args.pattern, modules=args.modules or None, workers=args.workers)
    return run_node_suite(args.files, node=args.node, workers=args.workers)


if __name__ == '__main__':
    raise SystemExit(main())
