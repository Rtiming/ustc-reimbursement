"""账单与平台订单解析器注册表（每次加载返回隔离字典，避免跨上下文污染）。

三种扩展方式：
  1. 表格账单（CSV、XLSX）和PDF明细表：写JSON配置放进`data/flow_parsers/`或流水处`parsers/`，
     `format`为`"table"`或`"pdf_table"`；不用改代码。
  2. 平台订单（外卖/电商/出行，支持多商品行项与优惠分摊）：写JSON配置，`format`为`"order_table"`或`"order_json"`。
  3. 其他格式（EML邮件附件、截图字段等）：写函数并用`register(Parser(...))`登记。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..store import REPO, FlowError

PROFILE_SCHEMA = 'flow-parser-profile.v1'


@dataclass
class Parser:
    name: str
    version: str
    channel: str
    kind: str
    detect: Callable[[Path, str], bool]
    parse: Callable[[Path], dict]
    origin: str = 'code'
    entity_kind: str = 'flow'  # 'flow' 或 'order'
    profile: dict = field(default_factory=dict)

    @property
    def maturity(self) -> str:
        return self.profile.get('verification_status', 'synthetic_ready')


def parse_file(path: Path, parser: Parser | None = None) -> dict:
    if parser is None:
        parser = detect(path, load())
    result = parser.parse(path)
    checks = result.get('checks', {})
    result['checks'] = {k: checks.get(k, result.get(k)) for k in ('count_check', 'balance_check', 'total_check')}
    return result


_CODE_REGISTRY: dict[str, Parser] = {}


def register(parser: Parser) -> Parser:
    """代码级自定义解析器登记入口；不存放JSON配置解析器，避免不同目录配置互相污染。"""
    _CODE_REGISTRY[parser.name] = parser
    return parser


def load(extra_dirs: list[Path] = (), *, entity_kind: str | None = None) -> dict[str, Parser]:
    """每次新建隔离注册表，加载仓库自带和本机私有配置（同名时本机私有覆盖仓库）。"""
    from . import orders, pdf_table, table
    builders = {
        'table': table.parser_from_profile,
        'pdf_table': pdf_table.parser_from_profile,
        'order_table': orders.parser_from_profile,
        'order_json': orders.parser_from_profile,
    }
    registry: dict[str, Parser] = dict(_CODE_REGISTRY)
    for directory in [REPO / 'data' / 'flow_parsers', *extra_dirs]:
        if not directory.is_dir():
            continue
        for file in sorted(directory.glob('*.json')):
            profile = json.loads(file.read_text(encoding='utf-8'))
            if profile.get('schema') != PROFILE_SCHEMA:
                raise FlowError(f'{file}: schema应为{PROFILE_SCHEMA}')
            fmt = profile.get('format', 'table')
            if fmt not in builders:
                raise FlowError(f'{file}: format只能是{"、".join(builders)}')
            parser = builders[fmt](profile, origin=str(file))
            registry[parser.name] = parser
    if entity_kind:
        return {k: v for k, v in registry.items() if v.entity_kind == entity_kind}
    return registry


def head_text(path: Path, limit: int = 60) -> str:
    """取文件开头若干行文字供识别；表格按常见编码试读，XLSX读第一张表前几行，JSON读前64KB。"""
    suffix = path.suffix.lower()
    if suffix == '.pdf':
        from .pdf_table import pdf_head_text
        return pdf_head_text(path, limit)
    if suffix in {'.xlsx', '.xlsm'}:
        from .table import read_xlsx_rows
        return '\n'.join(','.join(row) for row in read_xlsx_rows(path)[:limit])
    raw = path.read_bytes()[:65536]
    if len(raw) == 65536 and b'\n' in raw:
        raw = raw[:raw.rfind(b'\n') + 1]  # 截在整行处，免得把多字节中文切半导致解码失败
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return '\n'.join(raw.decode(encoding).splitlines()[:limit])
        except UnicodeDecodeError:
            continue
    return ''


def detect(path: Path, parsers: dict[str, Parser]) -> Parser:
    text = head_text(path)
    hits = [p for p in parsers.values() if p.detect(path, text)]
    if len(hits) != 1:
        names = '、'.join(p.name for p in hits) or '无'
        raise FlowError(f'{path.name}：自动识别到的解析器为{names}；请用--parser指定')
    return hits[0]
