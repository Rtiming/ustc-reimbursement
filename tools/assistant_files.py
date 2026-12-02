"""任务目录的JSON读写：私有权限、同目录原子替换。"""
import json
import os
from pathlib import Path
import time
import uuid

from platform_runtime import private_path


def _is_windows():
    return os.name == 'nt'


def read_json(path):
    target = Path(path)
    # Windows并发原子替换（如worker更新running.json/status.json）时，MSVCRT io.open可能短暂返回EACCES(errno=13, winerror=None)或WinError 5/32/33。
    for attempt in range(8):
        try:
            return json.loads(target.read_text(encoding='utf-8'))
        except PermissionError as error:
            transient = (
                _is_windows()
                and (
                    getattr(error, 'winerror', None) in {5, 32, 33}
                    or (getattr(error, 'winerror', None) is None and error.errno == 13)
                )
            )
            if not transient or attempt == 7:
                raise
            time.sleep(0.01 * 2 ** min(attempt, 3))


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 临时文件仍在同一私有目录，但不重复长业务文件名，避免先撞上Windows路径上限。
    tmp = path.with_name('.'+uuid.uuid4().hex+'.tmp')
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as stream:
            private_path(tmp)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        # Windows文件被短暂占用时有界重试，仍保留原子替换。
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                break
            except PermissionError as error:
                if os.name != 'nt' or getattr(error, 'winerror', None) not in {5, 32, 33} or attempt == 7:
                    raise
                time.sleep(0.01 * 2 ** min(attempt, 3))
    finally:
        tmp.unlink(missing_ok=True)
