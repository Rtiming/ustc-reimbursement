"""按原任务登记的身份读取冻结件，供恢复和独立回读登记使用。"""
from hashlib import sha256
from pathlib import Path


def frozen_bytes(path, expected_sha256, *, error="原任务冻结件SHA变化"):
    """校验并返回同一次读取的原字节，契约快照随冻结输入一并受保护。"""
    data = Path(path).read_bytes()
    if sha256(data).hexdigest() != expected_sha256:
        raise ValueError(error)
    return data


def frozen_text(path, expected_sha256, *, error="原任务冻结源码SHA变化"):
    # 历史适配器按read_text()拼接，散列仍绑定规范化前的原字节。
    return frozen_bytes(path, expected_sha256, error=error).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def original_script(receipt, expected, *, path=None, error="原任务脚本或SHA变化"):
    """同时校验回执源码SHA及由冻结计划重建的固定调用。"""
    registered_path = receipt.get("script")
    if path is None:
        path = registered_path
    elif registered_path is not None and Path(path).resolve() != Path(registered_path).resolve():
        raise ValueError(error)
    if not path or frozen_text(path, receipt.get("source_sha256"), error=error) != expected:
        raise ValueError(error)
