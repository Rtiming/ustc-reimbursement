"""标准库MIME邮件附件提取：从EML电子对账单或收据邮件里解出PDF/CSV/XLSX/ZIP附件，保留SHA并设只读。"""
from __future__ import annotations

import email
import os
from email import policy
from pathlib import Path

from ..store import FlowError, sha256_file

ALLOWED_SUFFIXES = {'.pdf', '.csv', '.xlsx', '.xlsm', '.zip', '.json'}


def extract_eml_attachments(eml_path: Path, out_dir: Path) -> list[dict]:
    if not eml_path.is_file():
        raise FlowError(f'邮件文件不存在：{eml_path}')
    msg = email.message_from_bytes(eml_path.read_bytes(), policy=policy.default)
    subject = str(msg.get('subject') or '')
    sender = str(msg.get('from') or '')
    date_hdr = str(msg.get('date') or '')
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        if not filename:
            continue
        safe_name = Path(filename).name
        if Path(safe_name).suffix.lower() not in ALLOWED_SUFFIXES:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        target = out_dir / safe_name
        if target.exists():
            # 同字节幂等复用；不同字节加短哈希避免覆写
            tmp_sha = sha256_file(target)
            import hashlib
            new_sha = hashlib.sha256(payload).hexdigest()
            if tmp_sha != new_sha:
                target = out_dir / f'{target.stem}_{new_sha[:8]}{target.suffix}'
        if not target.exists():
            target.write_bytes(payload)
            os.chmod(target, 0o444)
        extracted.append({
            'file': str(target), 'name': target.name, 'sha256': sha256_file(target),
            'bytes': target.stat().st_size, 'from_eml': eml_path.name,
            'subject': subject, 'sender': sender, 'date': date_hdr,
        })
    return extracted
