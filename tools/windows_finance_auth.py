"""兼容旧Windows命名入口；跨平台认证实现由finance_auth唯一维护。

保留旧CLI及导入模块身份，已有消费者和冻结的命令路径可以继续使用。
新调用使用finance_auth.py；不复制实现，也不改既有凭据/认证回执协议。
"""
import sys
import finance_auth as _implementation

if __name__ == '__main__':
    raise SystemExit(_implementation.main())
sys.modules[__name__] = _implementation
