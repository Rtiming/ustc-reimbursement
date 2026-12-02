"""人员维度：本人、成员和经办对象统一按姓名归一，记下学工号、学校账号和出现在哪些角色。

来源：lab people.csv、案件收款分配、学校单据申请人和收款人、台账付款人、AI费用使用人和收款人、
流水处config.json的members和school_accounts。只存姓名、学工号和角色，不存电话、证件号、卡号。
"""
from __future__ import annotations

import re
from collections import defaultdict

from .accounts import valid_holder


def build(view: dict, school_rows: list[dict], config: dict) -> dict[str, dict]:
    people: dict[str, dict] = defaultdict(lambda: {'ids': set(), 'accounts': set(), 'roles': set()})

    def add(name, role, pid='', account=''):
        name = (name or '').strip()
        if not valid_holder(name):
            return
        entry = people[name]
        entry['roles'].add(role)
        if pid:
            entry['ids'].add(pid)
        if account:
            entry['accounts'].add(account)

    owner = config.get('owner', '')
    if owner:
        add(owner, '本人')
    for userid, name in (config.get('school_accounts') or {}).items():
        add(name, '学校账号', account=userid)
    for name in config.get('members') or []:
        add(name, '成员')
    for p in view.get('people', []):
        add(p.get('name', ''), p.get('role', '') or '台账人员', p.get('student_id', ''))
    for p in view['payments']:
        add(p['_payer'], '付款人')
    for e in view['ai_expenses']:
        add(e.get('user', ''), '使用人')
        add(e['_payer'], '付款人')
        for name in re.split(r'[、；;,，/]', e.get('payee', '') or ''):
            add(name, '收款人')
    for case in view.get('cases', []):
        for p in case['payees']:
            add(p['name'], '收款人', p['person_id'])
    for row in school_rows:
        add(row['applicant'], '申请人', account=row['account'])
        for name in row['payees'].split('；'):
            add(name, '收款人')
    return {name: {'ids': sorted(v['ids']), 'accounts': sorted(v['accounts']), 'roles': sorted(v['roles'])}
            for name, v in sorted(people.items())}


def _person_tokens(text: str) -> set[str]:
    """把“甲方 2549.98；乙方 1307.68”等字段拆成精确姓名集合，防止短姓名子串误命中。"""
    tokens = set()
    for seg in re.split(r'[；;、,，/]+', text or ''):
        head = re.split(r'[\s（(]+', seg.strip(), maxsplit=1)[0]
        if head:
            tokens.add(head)
    return tokens


def involved(row: dict, person: str) -> bool:
    """一行（费用或报销单）是否涉及此人：精确按姓名边界匹配，避免子串串人。"""
    person = (person or '').strip()
    if not person:
        return False
    for key in ('付款人', '使用人', '收款人', '申请人', '收款分配'):
        if person in _person_tokens(row.get(key) or ''):
            return True
    return False
