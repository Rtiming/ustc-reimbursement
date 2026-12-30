"""解开银行、支付宝、微信发来的加密压缩包。

解压码只从标准输入或交互输入读一次，不写进任何文件、回执或日志；原压缩包不动。
ZipCrypto用标准库；AES（建行、邮储等）由进程内libarchive读取。
"""
from __future__ import annotations

import os
import shutil
import ctypes as C
import ctypes.util
import tempfile
import zipfile
from pathlib import Path

from .store import FlowError, publish_readonly, sha256_file


def member_name(info: zipfile.ZipInfo) -> str:
    """压缩包里的中文文件名：有UTF-8标记直接用；没有标记时先按UTF-8（mac、Linux的zip）、再按GBK（银行、Windows）。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode('cp437')
    except UnicodeEncodeError:
        return info.filename
    for encoding in ('utf-8', 'gbk'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


_member_name = member_name


def _is_aes(info: zipfile.ZipInfo) -> bool:
    return b'\x01\x99' in info.extra or info.compress_type == 99


def unlock(archive: Path, out_dir: Path, password: str) -> list[dict]:
    if not archive.is_file():
        raise FlowError(f'压缩包不存在：{archive}')
    if not password:
        raise FlowError('没有给解压码')
    out_dir.mkdir(parents=True, exist_ok=True)
    published = []
    try:
        with zipfile.ZipFile(archive) as zf, tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            names = [Path(member_name(i).replace('\\', '/')).name for i in infos]
            if len(names) != len(set(names)) or any(n in ('', '.', '..') for n in names):
                raise FlowError('压缩包内有无效或重复文件名')
            if any(os.path.lexists(out_dir / n) for n in names):
                raise FlowError('目标已存在，不覆盖')
            stage = Path(tmp)
            if any(_is_aes(i) for i in infos):
                _unlock_aes(archive, stage, password, infos)
            else:
                for info, name in zip(infos, names):
                    with zf.open(info, pwd=password.encode()) as src, (stage / name).open('xb') as dst:
                        shutil.copyfileobj(src, dst)
            digest = sha256_file(archive)
            receipts = []
            for name in names:
                target = out_dir / name
                src = stage / name
                original = src.stat()
                publish_readonly(src, target)
                published.append((target, original))
                receipts.append(dict(file=str(target), sha256=sha256_file(target), bytes=target.stat().st_size,
                                     from_archive=archive.name, archive_sha256=digest))
            return receipts
    except BaseException as exc:
        for target, original in published:
            # 回滚只处理本批已发布的文件。路径已更换或消失时保留现场。
            try:
                if not os.path.samestat(original, target.lstat()):
                    continue
                if os.name == 'nt':
                    target.chmod(0o600)
                target.unlink()
            except FileNotFoundError:
                continue
        if isinstance(exc, (zipfile.BadZipFile, RuntimeError, OSError)):
            raise FlowError('无法解压，请核对压缩包、解压码及目标目录') from exc
        raise


def _unlock_aes(archive, stage, password, infos):
    libname = ctypes.util.find_library('archive')
    if not libname:
        raise FlowError('AES解压需要安装libarchive')
    lib = C.CDLL(libname)

    def bind(name, result, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
        return fn

    ptr = C.c_void_p
    new = bind('archive_read_new', ptr)
    free = bind('archive_read_free', C.c_int, ptr)
    support = bind('archive_read_support_format_zip', C.c_int, ptr)
    passphrase = bind('archive_read_add_passphrase', C.c_int, ptr, C.c_char_p)
    open_file = bind('archive_read_open_filename', C.c_int, ptr, C.c_char_p, C.c_size_t)
    next_header = bind('archive_read_next_header', C.c_int, ptr, C.POINTER(ptr))
    pathname = bind('archive_entry_pathname', C.c_char_p, ptr)
    read = bind('archive_read_data', C.c_ssize_t, ptr, ptr, C.c_size_t)
    names = {i.filename.encode('utf-8' if i.flag_bits & 0x800 else 'cp437'):
             Path(member_name(i).replace('\\', '/')).name for i in infos}
    handle = new()
    if not handle:
        raise FlowError('无法初始化libarchive')
    try:
        if support(handle) < 0 or passphrase(handle, password.encode()) < 0 or open_file(
                handle, os.fsencode(archive), 65536) < 0:
            raise FlowError('无法打开AES压缩包')
        entry, buf = ptr(), C.create_string_buffer(65536)
        while True:
            rc = next_header(handle, C.byref(entry))
            if rc == 1:
                break
            if rc < 0:
                raise FlowError('压缩包目录损坏或文件名无法读取')
            name = pathname(entry)
            if name and name.endswith(b'/'):
                continue
            output = names.pop(name, None)
            if output is None:
                raise FlowError('压缩包文件名与中央目录不一致')
            with (stage / output).open('xb') as dst:
                while True:
                    size = read(handle, buf, len(buf))
                    if size < 0:
                        raise FlowError('解压码错误或AES数据损坏')
                    if size == 0:
                        break
                    dst.write(buf.raw[:size])
        if names:
            raise FlowError('压缩包缺少登记的文件')
    finally:
        free(handle)
