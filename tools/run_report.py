"""批量工具的统一回传：有问题就说清哪一项、哪一步、什么原因、下一步怎么办。

用户2026-11-09要求整个项目都按这个合同回传，规则见docs/工程规范.md。
结果固定写到调用方给的位置，登录受阻、程序崩溃也一样，操作者和AI不用翻日志猜。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import uuid

SCHEMA = 'ustc-run-report-v1'
COMPLETE, PARTIAL, BLOCKED, ERROR = 'complete', 'partial', 'blocked', 'error'
EXIT_CODES = {COMPLETE: 0, BLOCKED: 2, PARTIAL: 3, ERROR: 4}
STATUS_LABEL = {COMPLETE: '全部完成', PARTIAL: '部分完成', BLOCKED: '受阻，未完成', ERROR: '程序异常'}
# 学校打印链的步骤名和“财务已处理”的判定，批量工具共用一份。
PRINT_STAGES = {'query': '读取单据', 'print_check': '学校打印检查', 'print_option': '写入打印选项', 'print_prepare': '学校打印准备',
                'print_initialize': '学校打印初始化', 'pdf_generate': '学校生成PDF', 'pdf_download': '下载PDF', 'ready': '传输PDF'}
PROCESSED_TEXT = re.compile('已处理|请勿重复打印')


class RunReport:
    def __init__(self, tool, action, latest_path):
        self.tool, self.action = tool, action
        self.latest_path = Path(latest_path) if latest_path is not None else None
        self.started_at = dt.datetime.now().isoformat(timespec='seconds')
        self.problems = []
        self.result = None

    def add_problem(self, stage, reason, next_step, *, item='', category='', original=''):
        """stage是出问题的那一步，original保留学校或系统的原话，不改写。"""
        self.problems.append({'item': str(item), 'stage': stage, 'category': category, 'reason': reason,
                              'original': str(original)[:600], 'next_step': next_step})

    def finish(self, status=None, *, summary='', counts=None, outputs=None, **details):
        status = status or (PARTIAL if self.problems else COMPLETE)
        self.result = {'schema': SCHEMA, 'tool': self.tool, 'action': self.action, 'status': status,
                       'status_label': STATUS_LABEL[status], 'exit_code': EXIT_CODES[status], 'summary': summary,
                       'started_at': self.started_at, 'finished_at': dt.datetime.now().isoformat(timespec='seconds'),
                       'counts': counts or {}, 'outputs': outputs or {}, 'problems': self.problems, **details}
        if self.latest_path:
            write_json(self.latest_path, self.result)
        return self.result

    def lines(self):
        """给人看的结尾；机器读同内容的JSON。"""
        return format_lines(self.result or {})


def format_lines(result):
    output = ['结果：%s。%s' % (result.get('status_label', '未结束'), result.get('summary', ''))]
    problems = result.get('problems') or []
    if problems:
        output.append('问题 %d 项：' % len(problems))
        for index, problem in enumerate(problems, 1):
            parts = [problem['item']] if problem['item'] else []
            parts += ['环节：' + problem['stage'], '原因：' + problem['reason']]
            if problem['original'] and problem['original'] != problem['reason']:
                parts.append('原话：' + problem['original'][:160])
            parts.append('下一步：' + problem['next_step'])
            output.append('%d. %s' % (index, ' ｜ '.join(parts)))
    return output


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + uuid.uuid4().hex + '.part')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
