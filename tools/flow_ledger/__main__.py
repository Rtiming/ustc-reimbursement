"""`python3 tools/flow_ledger <命令>`的入口。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flow_ledger.cli import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())
