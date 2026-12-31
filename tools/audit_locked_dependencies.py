"""Run the full lock audit. Preserve the raw report even for a temporary warning."""

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
LOCKS = ('requirements-mcp.lock.txt', 'requirements-materials.lock.txt', 'requirements-ocr.lock.txt')
PILLOW = ('pillow', '13.0.0')
ADVISORY = 'GHSA-rr9w-vmjp-9cg9'
IDS = {ADVISORY, 'CVE-2026-137940'}
EXPIRES = datetime(2027, 1, 8, tzinfo=timezone.utc)


def package(name, version):
    return re.sub(r'[-_.]+', '-', name).lower(), version


def locked_packages(root):
    pins = []
    for name in LOCKS:
        for line in (root / name).read_text(encoding='utf-8-sig').splitlines():
            pin = line.partition('#')[0].strip()
            if pin:
                match = re.fullmatch(r'([\w.-]+)==([\w.+-]+)', pin)
                if not match:
                    raise ValueError(f'Expected an exact pin in {name}')
                pins.append(package(*match.groups()))
    if not pins:
        raise ValueError('No locked packages')
    return Counter(pins)


def check_image_imports(root):
    # Also check Python snippets embedded in workers and literal dynamic imports.
    restricted = re.compile(rb'\b(?:ImageMath|_imagingmath)\b|\bfrom\s+PIL\s+import\s+\*')
    for path in [*root.glob('*.py'), *(root / 'tools').rglob('*.py')]:
        if path != Path(__file__) and restricted.search(path.read_bytes()):
            raise ValueError(f'ImageMath reference in {path.relative_to(root)}')


def latest_pillow():
    with urlopen('https://pypi.org/pypi/pillow/json', timeout=15) as response:
        return json.load(response)['info']['version']


def evaluate(root, report, exit_code, now):
    """Return a warning or an empty string. Any other outcome fails the check."""
    rows = report['dependencies']
    if not isinstance(rows, list) or any(
        'skip_reason' in row or not isinstance(row.get('vulns'), list) for row in rows
    ):
        raise ValueError('Incomplete dependency audit')
    audited = Counter(package(row['name'], row['version']) for row in rows)
    if audited != locked_packages(root):
        raise ValueError('Audit does not cover the exact locked versions')
    findings = [(package(row['name'], row['version']), vuln) for row in rows for vuln in row['vulns']]
    if not findings and exit_code == 0:
        return ''
    if exit_code != 1 or len(findings) != 1:
        raise ValueError(f'Audit exit {exit_code}, {len(findings)} findings. See dependency-audit.json')
    pin, vuln = findings[0]
    if (pin != PILLOW or vuln['id'] not in IDS or not isinstance(vuln['aliases'], list)
            or not set(vuln['aliases']) <= IDS
            or vuln['fix_versions'] != [] or now >= EXPIRES):
        raise ValueError('Blocking dependency finding. See dependency-audit.json')
    check_image_imports(root)
    if latest_pillow() != PILLOW[1]:
        raise ValueError('Pillow release changed. Recheck the advisory and update the lock')
    return (f'Pillow {PILLOW[1]} still has {ADVISORY}. No ImageMath references found in application '
            f'sources. Temporary warning expires {EXPIRES.date()} UTC or on a new release.')


def main():
    args = [sys.executable, '-m', 'pip_audit']
    for name in LOCKS:
        args.extend(('-r', name))
    args.extend(('--strict', '--no-deps', '--disable-pip', '--desc', 'off', '-f', 'json'))
    result = subprocess.run(args, cwd=ROOT, stdout=subprocess.PIPE)
    (ROOT / 'dependency-audit.json').write_bytes(result.stdout)
    warning = evaluate(ROOT, json.loads(result.stdout), result.returncode, datetime.now(timezone.utc))
    if warning:
        print(f'::warning title=Pillow dependency advisory::{warning}')
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
                summary.write(f'**Warning**  {warning} [Advisory](https://github.com/advisories/{ADVISORY})\n')


if __name__ == '__main__':
    main()
