"""收件：把账单原件取进流水处`收件/<批次>/`，严格留存（只读、记SHA和来源），再整批解析导入。

  邮件附件：从邮件归档节点（chat-archive，按SHA存内容）按主题词和时间查出带附件的账单邮件，scp取回并核SHA；
  手机文件：用android_media（MCP `phone_media_pull`）拉回后，`intake register`登记进清单；
  解压：`unlock`（解压码从标准输入读一次，不落盘）；
  导入：`intake import`对批次里能识别的账单逐份导入，银行PDF按表头卡号尾号自动对到账户。
批次清单`清单.json`是这一批原件的正本说明；原件只读，归档节点另有同SHA副本。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import zipfile
from pathlib import Path

from .store import FlowError, now, publish_readonly, safe_child_path, sha256_file, write_json
from .unlock import member_name

DEFAULT_KEYWORDS = ['交易流水', '交易明细', '历史明细', '账单', '对账单', '流水证明', '流水明细']
REMOTE_QUERY = r'''
import json, sqlite3, sys
args = json.loads(sys.argv[1])
con = sqlite3.connect("file:" + args["db"] + "?mode=ro", uri=True)
like = " or ".join("e.subject like ?" for _ in args["keywords"])
sql = ("select e.observation_id, e.sent_at, e.sender_display, e.subject, m.sha256, m.size, m.storage_path "
       "from events e join media m on m.observation_id = e.observation_id "
       "where e.channel = 'mail' and e.sent_at >= ? and m.kind = 'attachment' and (" + like + ") order by e.sent_at")
rows = con.execute(sql, [args["since"]] + ["%" + k + "%" for k in args["keywords"]]).fetchall()
print(json.dumps([dict(zip(["observation_id", "sent_at", "sender", "subject", "sha256", "size", "storage_path"], r))
                  for r in rows], ensure_ascii=False))
'''


def _archive(config: dict) -> dict:
    a = config.get('archive') or {}
    host = str(a.get('host') or '').strip()
    root = str(a.get('root') or '').strip()
    if not host or not root:
        raise FlowError('未在config.json配置archive.host与archive.root，请先配置归档节点后再执行intake mail')
    return {'host': host, 'root': root}


def _ssh(host: str, command: list[str], timeout: int = 60) -> str:
    proc = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=12', host,
                           ' '.join(shlex.quote(c) for c in command)], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise FlowError(f'连不上邮件归档节点{host}：{proc.stderr.strip()[:160]}')
    return proc.stdout


def mail_list(config: dict, since: str, keywords: list[str] | None = None) -> list[dict]:
    """只读查归档索引：since（ISO，UTC或带时区）之后、主题含关键词、带附件的邮件。不读正文。"""
    arc = _archive(config)
    args = {'db': f'{arc["root"]}/index/chat.db', 'since': since,
            'keywords': keywords or config.get('mail_keywords') or DEFAULT_KEYWORDS}
    out = _ssh(arc['host'], ['python3', '-c', REMOTE_QUERY, json.dumps(args, ensure_ascii=False)])
    return json.loads(out or '[]')


def _manifest(batch: Path) -> dict:
    path = batch / '清单.json'
    if path.is_file():
        manifest = json.loads(path.read_text(encoding='utf-8'))
        for entry in manifest['files']:
            # 兼容从旧版Windows同步过来的相对路径，在明确写清单时才更新文件。
            rel = entry['file']
            if '\\' in rel and (os.name == 'nt' or not (batch / rel).is_file()):
                rel = rel.replace('\\', '/')
            original = batch / rel
            if not original.resolve().is_relative_to(batch.resolve()) or original.is_symlink():
                raise FlowError('清单原件须位于本批次目录内')
            entry['file'] = rel
        return manifest
    return {'schema': 'flow-intake-batch.v1', 'batch': batch.name, 'created_at': now(), 'files': [], 'pending': []}


def _members(path: Path) -> list[dict]:
    if path.suffix.lower() != '.zip':
        return []
    try:
        with zipfile.ZipFile(path) as zf:
            out = []
            for i in zf.infolist():
                name = member_name(i)
                out.append({'name': name, 'size': i.file_size, 'encrypted': bool(i.flag_bits & 1),
                            'encryption': 'AES' if b'\x01\x99' in i.extra else ('ZipCrypto' if i.flag_bits & 1 else '')})
            return out
    except zipfile.BadZipFile:
        return []


def _safe(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', '_', text).strip('_')[:40] or '附件'


def mail_fetch(config: dict, batch: Path, items: list[dict], apply: bool = False) -> dict:
    """按SHA从归档内容库取回附件到`<批次>/邮件附件/`，核SHA、设只读、写清单。已存在同SHA的跳过。"""
    arc = _archive(config)
    manifest = _manifest(batch)
    have = {f['sha256'] for f in manifest['files']}
    plan = []
    for item in items:
        if item['sha256'] not in have:
            plan.append(item)
            have.add(item['sha256'])
    result = {'batch': str(batch), 'found': len(items), 'new': len(plan), 'skipped_existing': len(items) - len(plan),
              'files': [], 'applied': False}
    if not apply:
        result['files'] = [{'subject': i['subject'], 'sent_at': i['sent_at'], 'sha256': i['sha256'], 'bytes': i['size']}
                           for i in plan]
        return result
    folder = batch / '邮件附件'
    folder.mkdir(parents=True, exist_ok=True)
    for item in plan:
        ext = Path(item['storage_path']).suffix or '.bin'
        name = f'{_safe(item["subject"])}_{item["sha256"][:8]}{ext}'
        target = safe_child_path(folder, name, label='邮件附件')
        if not target.exists():
            # 暂存文件不用原扩展名，传输中断时不能被整批导入识别为账单。
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                stage = Path(tmp) / 'payload.part'
                proc = subprocess.run(['scp', '-q', '-o', 'BatchMode=yes', f'{arc["host"]}:{arc["root"]}/{item["storage_path"]}',
                                       str(stage)], capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    raise FlowError(f'取不回{item["subject"]}：{proc.stderr.strip()[:120]}')
                if not stage.is_file() or sha256_file(stage) != item['sha256']:
                    raise FlowError(f'{target.name}的临时副本摘要不符，未存入批次')
                publish_readonly(stage, target)
        if not target.is_file() or sha256_file(target) != item['sha256']:
            raise FlowError(f'{target.name}已有同名文件且摘要不符，保留现场，请核对原件')
        os.chmod(target, 0o444)
        entry = {'file': target.relative_to(batch).as_posix(), 'sha256': item['sha256'], 'bytes': item['size'],
                 'sender': item['sender'], 'sent_at_utc': item['sent_at'], 'subject': item['subject'],
                 'archive_observation': item['observation_id'],
                 'archive_copy': f'{arc["host"]}:{arc["root"]}/{item["storage_path"]}', 'members': _members(target),
                 'status': '已存原件'}
        manifest['files'].append(entry)
        result['files'].append(entry)
        # 下一份附件中断时，成功项仍有来源回执，可按摘要接续。
        write_json(batch / '清单.json', manifest)
    result['applied'] = True
    return result


def register(batch: Path, files: list[Path], via: str) -> dict:
    """把已拉到本机的原件（手机下载、截图等）登记进批次清单：记SHA、设只读；同SHA只记一次。"""
    manifest = _manifest(batch)
    have = {f['sha256'] for f in manifest['files']}
    added = []
    for path in files:
        if not path.is_file():
            raise FlowError(f'文件不存在：{path}')
        try:
            rel = path.resolve().relative_to(batch.resolve()).as_posix()
        except ValueError as exc:
            raise FlowError(f'{path}不在批次目录{batch}里；先放进批次再登记') from exc
        sha = sha256_file(path)
        os.chmod(path, 0o444)
        if sha in have:
            continue
        entry = {'file': rel, 'sha256': sha, 'bytes': path.stat().st_size, 'obtained_via': via,
                 'members': _members(path), 'status': '已存原件'}
        manifest['files'].append(entry)
        have.add(sha)
        added.append(entry)
    write_json(batch / '清单.json', manifest)
    return {'batch': str(batch), 'added': len(added), 'files': added}


IMPORTABLE = {'.csv', '.xlsx', '.xlsm', '.pdf', '.json'}


def batch_files(batch: Path) -> list[Path]:
    """批次里可导入的账单与平台订单：解压出来的、手机拉回的、邮件里本身没加密的。跳过清单.json、媒体拉取回执、截图、压缩包。"""
    for entry in _manifest(batch)['files']:
        original = batch / entry['file']
        if not original.is_file() or sha256_file(original) != entry['sha256']:
            raise FlowError(f'已登记原件缺失或摘要变化，批次未导入：{entry["file"]}')
    out = []
    for path in sorted(batch.rglob('*')):
        if (path.is_file() and path.suffix.lower() in IMPORTABLE
                and path.name != '清单.json'
                and not path.name.startswith('media-receipt-')
                and '截图' not in path.parts[-2]):
            out.append(path)
    return out


def status(batch: Path, imported_sha: set[str], *, write: bool = False) -> dict:
    """按原件、解压文件和导入摘要计算收件状态。显式write时保存核对时间和清单。"""
    manifest = _manifest(batch)
    pending = []
    for entry in manifest['files']:
        path = batch / entry['file']
        if not path.is_file() or sha256_file(path) != entry['sha256']:
            entry['status'] = '原件不见了' if not path.is_file() else '原件摘要变化'
            entry.pop('imported', None)
            entry.pop('unlocked', None)
            pending.append(entry['file'])
            continue
        if path.suffix.lower() == '.zip':
            out_dir = batch / '解压' / path.stem
            files = sorted(f for f in out_dir.glob('*') if f.is_file()) if out_dir.is_dir() else []
            entry['unlocked'] = [{'file': f.relative_to(batch).as_posix(), 'sha256': sha256_file(f),
                                  'imported': sha256_file(f) in imported_sha} for f in files]
            entry['status'] = '已解压' if files else '加密原件已存，待解压码'
            if not files:
                pending.append(entry['file'])
        elif path.suffix.lower() in IMPORTABLE:
            entry['imported'] = entry['sha256'] in imported_sha
            entry['status'] = '已导入' if entry['imported'] else '已存原件，未导入'
        else:
            entry['status'] = entry.get('status') or '已存原件'
    if write:
        manifest['checked_at'] = now()
        write_json(batch / '清单.json', manifest)
    return {'batch': str(batch), 'files': len(manifest['files']), 'pending': pending,
            'by_status': {s: sum(1 for e in manifest['files'] if e['status'] == s)
                          for s in sorted({e['status'] for e in manifest['files']})}}
