"""全链互通：两层视图、到账守恒与应收往来都由正本、学校单据和流水推出，不手填。

  报销单总表：每张单一行（学校单号；没有单号的本地报销单），谁申请、给谁打多少、学校什么状态、各人到账没有、
              本地明细合计和单据金额差多少。覆盖本人和经办的别人的报销。
  费用明细总表：每笔经济费用一行（自动归并AI费用与同付款/同单号待报费用重复行，保留别名可追溯），
              挂到有效在用单（已撤销单只留溯源不重复计额），带付款账户、流水核对、发票、保守到账分摊与派生状态。
  应收与成员往来：按人汇总应收/已收/未收，以及“付款人与收款人不同”的成员垫付和成员结清流水。
"""
from __future__ import annotations

import re
from collections import defaultdict, deque
from decimal import Decimal

from .accounts import resolve
from .school import state_of, merge_observations
from .school_inflows import SCHOOL_NAMES, analyze_school_inflows, voucher_key_of_claim, voucher_keys
from .school_inflows import voucher_key_of_flow as voucher_key_of_flow
from .store import day, fmt_money, money, norm_ref, now, parse_time, stable_id

ITEM_COLUMNS = ['类别', '编号', '存放处', '经费归属', '说明', '使用人', '付款人', '金额', '付款日期', '付款账户', '交易号或订单号',
                '流水核对', '发票', '本地报销单', '学校单号', '学校状态', '学校付款日', '收款人', '已到账', '核减金额', '未到账', '到账日期', '到账依据',
                '派生状态', '要处理', '本地案件', '本地状态原文']
CLAIM_COLUMNS = ['学校单号', '本地案件', '本地报销单', '类型', '申请日期', '经费卡', '摘要', '申请人', '办理账号', '申报额', '已到账', '核减金额', '未到账',
                 '收款分配', '学校状态', '派生状态', '审批完成日', '学校付款日', '到账情况', '本地明细笔数', '本地明细金额',
                 '明细差额', '要处理', '状态观测时间']
RECEIVABLE_COLUMNS = ['人员', '币种', '审核核减', '已申报或已交出应收', '已到账', '未到账余额', '待建单或待开票', '涉单笔数', '涉本人垫付代收差额', '成员结清净转入', '备注']
COLUMNS = ITEM_COLUMNS  # 兼容旧名
INVOICE20 = re.compile(r'(?<!\d)\d{20}(?!\d)')
SERIAL = re.compile(r'(?<!\d)2[56]\d{7}(?!\d)')  # 学校单号：9位，25、26开头
HAS_INVOICE_TEXT = re.compile(r'已收票|票额已分配|已开票|合票')


_CLAUSE_SPLIT = re.compile(r'[，,；;：:。！!\n]+|并且|但是|同时|[且但]')
_SELF_CONTAINED_NEG = re.compile(
    r'未曾部分(?:已)?到账|尚未到账|未全额到账|未确认到账|未到账|待到账|未报销|未开票'
)
_DOUBT_OR_NEG = re.compile(
    r'[？?]|未曾|尚未|没有证据|无证据|并非|不能确认|无法确认|尚不能|待确认|是否|待核|'
    r'未确认|没确认|不确认|未全额|未到账|待到账|未收|未付|不曾|没有|无到账|尚未到账'
)
_REVOKED_NEG = re.compile(
    r'(?:未曾|尚未|并未|并非|不能确认|无法确认|待确认|待核|没有证据|无证据|是否|未|非|没|不)'
    r'[^，,；;：:。！？!?且并和与]{0,8}(?:取消|撤销|作废)'
)
_REVOKED_NONTERMINAL = re.compile(
    r'(?:取消|撤销|作废)(?:申请|通知|审批|审核|中|流程|手续)|(?:申请|拟|待|计划|准备|提出|提交)(?:取消|撤销|作废)'
)
_REVOKED_AFFIRM = re.compile(
    r'^(?:取消|撤销|作废)$|(?:已|原单|本单|旧单|单据|正式)(?:被)?(?:取消|撤销|作废)|(?:取消|撤销|作废)(?:成功|完成|重建|重做|重开|换单|后)'
)
_PARTIAL_NEG = re.compile(r'(?:未曾|未|非|没|并非|不能确认|无法确认|尚未|是否|没有证据|无证据).{0,6}部分(?:已)?到账')


def local_state(status: str) -> str:
    """本地报销单状态原文 → 派生状态（仅明确肯定终态陈述进入终态，过程/申请/通知/否定/疑问保留非终态）。"""
    status = (status or '').strip()
    if not status:
        return '本地草案'
    # 保留句末问号用于疑问判定，仅按非疑问标点分句
    clauses = [c.strip() for c in _CLAUSE_SPLIT.split(status) if c.strip()]
    has_partial = False
    has_paid = False
    has_pending_payout = False
    has_reimb = False
    for raw_clause in clauses:
        is_question = bool(re.search(r'[？?]|是否|待确认|待核|无法确认|不能确认|尚未确认|没有证据|无证据', raw_clause))
        # 先剥离自包含的前置非撤销否定短语（如“未到账”），防止其否定前缀跨词吞掉后续独立的“已撤销”
        stripped_for_revoke = _SELF_CONTAINED_NEG.sub('', raw_clause)
        # 含撤销/取消/作废的过程对象词（申请/通知/审批/流程等）整句保留动作对象，不进入原单已撤销终态
        if not _REVOKED_NONTERMINAL.search(stripped_for_revoke):
            clause_after_revoke = _REVOKED_NEG.sub('', stripped_for_revoke).strip()
            if _REVOKED_AFFIRM.search(clause_after_revoke):
                if not is_question:
                    return '已撤销'
                continue
        # 后续到账/报销判定在剥离否定撤销短语后的句子上执行
        clause = _REVOKED_NEG.sub('', raw_clause) if stripped_for_revoke == raw_clause else raw_clause
        if re.search(r'部分(?:已)?到账', clause):
            if _PARTIAL_NEG.search(clause) or is_question:
                has_pending_payout = True
            else:
                has_partial = True
            continue
        if _DOUBT_OR_NEG.search(clause):
            if re.search(r'到账|未收|未付', clause):
                has_pending_payout = True
            continue
        if re.search(r'已(?:全额)?到账', clause):
            has_paid = True
        elif '已报销' in clause:
            has_reimb = True
    if has_partial:
        return '部分到账'
    if has_paid and not has_pending_payout:
        return '已到账'
    if has_pending_payout:
        return '待核到账'
    if has_reimb:
        return '已报销（本地记录）'
    return '本地草案'


class Index:
    """把各正本按`(home, id)`作用域建索引，供两层视图共用，避免跨账本同号误串。"""

    def __init__(self, view, school_rows, flows, links, settlements, accounts, config):
        self.view, self.accounts, self.config = view, accounts, config
        self.owner = config.get('owner', '')
        self.payments = {(p['_home'], p['payment_id']): p for p in view['payments']}
        self.invoices_scoped = defaultdict(list)
        for inv in view['invoices']:
            if inv.get('invoice_no'):
                self.invoices_scoped[inv['_home'], inv['invoice_no']].append(inv)
        self.inv_by_payment = defaultdict(set)  # (home, payment_id) -> {invoice_no}
        self.pay_by_invoice = defaultdict(set)  # (home, invoice_no) -> {payment_id}
        for ip in view['invoice_payments']:
            h, pid, ino = ip['_home'], ip.get('payment_id', ''), ip.get('invoice_no', '')
            if pid and ino:
                self.inv_by_payment[(h, pid)].add(ino)
                self.pay_by_invoice[(h, ino)].add((h, pid))
        self.claims = {(c['_home'], c['claim_id']): c for c in view['claims']}
        self.claims_by_invoice = defaultdict(set)  # (home, invoice_no) -> {(home, claim_id)}
        for ci in view['claim_items']:
            h, ino, cid = ci['_home'], ci.get('invoice_no', ''), ci.get('claim_id', '')
            if ino and cid:
                self.claims_by_invoice[(h, ino)].add((h, cid))
        self.school = {}
        for row in merge_observations(school_rows):
            self.school[row['serial_no']] = row
        self.cases_by_serial = defaultdict(list)
        for case in view.get('cases', []):
            if case['serial']:
                self.cases_by_serial[case['serial']].append(case)
        self.cancelled = {s for c in view.get('cases', []) for s in c['cancelled_serials']}
        self.flow_links = defaultdict(list)
        for link in links:
            self.flow_links[(link['target_kind'], link['target_home'], link['target_id'])].append(link['flow_id'])
        self.flows = {f['flow_id']: f for f in flows}
        self.covered = defaultdict(set)
        for f in flows:
            if f['account_id']:
                self.covered[f['account_id']].add(day(f['occurred_at']))
        self.settlements = defaultdict(list)
        for s in settlements:
            self.settlements[s['serial_no']].append(s)


# ---------- 费用明细 ----------

def _flow_check(ix: Index, kind: str, home: str, target_id: str, account: str, date: str) -> str:
    flow_ids = ix.flow_links.get((kind, home, target_id)) or []
    if flow_ids:
        f = ix.flows.get(flow_ids[0], {})
        return f'已核到：{f.get("channel", "")} {day(f.get("occurred_at", ""))}'
    days = ix.covered.get(account)
    if days and date and min(days) <= day(date) <= max(days):
        return '账单已导入但没找到'
    return '账户账单未导入' if account else '付款账户不明'


def _derive_item(ix, school_row, local_status, ai_stage, has_invoice, invoice_status, route, received, expected,
                 live_serials, rules):
    if route == '历史查重':
        return '历史查重', ''
    local = local_state(local_status)
    if local == '已撤销' or ai_stage == 'canceled':
        return '原单已撤销', '需要重新建单或确认不报'
    if local in {'待核到账', '部分到账'}:
        return local, ''
    if school_row:
        state, issue = state_of(school_row, rules)
        if state == '学校已付款':
            if received is not None and expected is not None and received >= expected:
                return '已到账', ''
            if received is not None and received > 0:
                return '部分到账', f'到账{fmt_money(received)}少于应收{fmt_money(expected)}'
        return state, (school_row['status_name'] if issue else '')
    if local == '已到账':
        return local, ''
    if local == '已报销（本地记录）':
        return local, ''
    if ai_stage == 'draft':
        return '已建草稿', ''
    if ai_stage == 'partial_paid':
        return '部分到账', ''
    if live_serials:
        return '有单号未见学校状态', '学校单据回执里没有这张单'
    if '待开票' in invoice_status:
        return '待开票', ''
    if has_invoice or HAS_INVOICE_TEXT.search(invoice_status):
        return '有票未建单', ''
    return '缺票', ''


def _extract_ai_claims(claims_dict: dict) -> tuple[list[str], list[str], Decimal | None, Decimal | None]:
    """拆出AI费用finance_claims里的有效在用单、已撤销单、核定额兜底和已登记到账额。"""
    active, canceled = [], []
    claim_amount = None
    claim_received = None
    for sn, info in (claims_dict or {}).items():
        if isinstance(info, dict) and info.get('stage') == 'canceled':
            canceled.append(sn)
            continue
        active.append(sn)
        if isinstance(info, dict):
            amt = money(info.get('amount'))
            if amt is not None and claim_amount is None:
                claim_amount = amt
            rec = money(info.get('received'))
            if rec is not None and rec > 0:
                claim_received = (claim_received or Decimal('0')) + rec
    return active, canceled, claim_amount, claim_received


def _extract_draft_refs(d: dict, pays: list[dict]) -> set[str]:
    refs = set()
    for p in pays:
        if p.get('_ref'):
            refs.add(p['_ref'])
    for m in re.findall(r'\d{12,}', f'{d.get("expense_id", "")} {d.get("payment_id", "")} {d.get("description", "")}'):
        refs.add(m)
    return refs


SCOPE_STATES = {'self_paid': '自付不报', 'corporate': '学校对公', 'conditional': '条件待核', 'received': '已到账'}


def _apply_scope(item, source):
    text = ' '.join(str(source.get(k) or '') for k in ('status', 'note', 'description', 'progress'))
    scope = re.search(r'\[scope:(\w+)\]', text)
    state = SCOPE_STATES.get(scope[1]) if scope else None
    if (money(item['金额']) or Decimal(0)) < 0 or '内部调整' in text:
        state = '内部调整'
    if state:
        item['_scope_state'] = state
        item['派生状态'] = state
        item['要处理'] = '核实报销条件' if state == '条件待核' else ''


def build_items(ix: Index, rules: dict) -> list[dict]:
    view = ix.view
    items, used_payments, used_invoices = [], set(), set()
    # 建立确定性归并索引：同存放处同expense_id、一对一同(home, payment_id, amount)或跨存放处同强单号+同额的待报费用并到AI费用别名
    ai_by_home_id: dict[tuple[str, str], dict] = {}
    ai_by_home_pay = defaultdict(list)
    ai_by_ref_amt = defaultdict(list)

    def payment_rows(home, ids):
        rows = []
        for pid in ids:
            if (home, pid) in ix.payments:
                rows.append(ix.payments[home, pid])
        return rows

    def claims_for_invoices(home: str, invoice_nos: list[str]):
        out = []
        for no in invoice_nos:
            keys = set(ix.claims_by_invoice.get((home, no), ()))
            for inv in ix.invoices_scoped.get((home, no), []):
                if inv.get('current_claim_id'):
                    keys.add((inv['_home'], inv['current_claim_id']))
            for k in sorted(keys):
                if k in ix.claims and ix.claims[k] not in out:
                    out.append(ix.claims[k])
        return out

    def finish(item, pays, invoice_nos, claims, serials, *, canceled_serials=(), ai_stage='', received=None,
               received_date='', invoice_status='', local_status='', route='', link_kind='payment'):
        pay = pays[0] if pays else {}
        account = resolve(pay.get('method', ''), pay.get('_payer', ''), ix.accounts) if pay else ''
        all_serials = list(dict.fromkeys([*serials, *[c['form_no'] for c in claims if c.get('form_no')]]))
        canceled_set = set(ix.cancelled) | set(canceled_serials)
        live = [s for s in all_serials if s not in canceled_set]
        dead = list(dict.fromkeys([s for s in all_serials if s in canceled_set] + [s for s in canceled_serials if s not in live]))
        school_row = next((ix.school[s] for s in reversed(live) if s in ix.school), None)
        expected = money(item['金额'])
        basis = 'AI台账登记' if (received is not None and received > 0) else ''
        payee = item.get('收款人') or (school_row or {}).get('payees', '')
        if claims and not local_status:
            local_status = '；'.join(c.get('status', '') for c in claims)
        state, todo = _derive_item(ix, school_row, local_status, ai_stage, bool(invoice_nos), invoice_status, route,
                                   received, expected, live, rules)
        if dead and not live:
            state, todo = '原单已撤销', '需要重新建单或确认不报'
        if pay:
            kind, home, tid = 'payment', pay['_home'], pay['payment_id']
        else:
            kind, home, tid = link_kind, item['存放处'], item['编号']
        refs = [norm_ref(p.get('transaction_ref', '')) for p in pays]
        pay_date = item.get('付款日期') or pay.get('date', '')
        cases = sorted({c['case_id'] for s in live for c in ix.cases_by_serial.get(s, [])})
        item.update({
            '付款人': item.get('付款人') or pay.get('_payer', ''), '付款日期': pay_date, '付款账户': account,
            '交易号或订单号': item.get('交易号或订单号') or '；'.join(r for r in refs if r),
            '流水核对': _flow_check(ix, kind, home, tid, account, pay_date) if (pay or item.get('交易号或订单号')) else '',
            '发票': '；'.join(sorted(n for n in invoice_nos if n)),
            '本地报销单': '；'.join(f'{c["claim_id"]}（{c.get("status", "")}）' for c in claims),
            '学校单号': '；'.join(live + [f'{s}（已撤销）' for s in dead]),
            '学校状态': (school_row or {}).get('status_name', ''),
            '学校付款日': (school_row or {}).get('voucher_date', '') if school_row and '支付完成' in school_row['status_name'] else '',
            '收款人': payee, '已到账': fmt_money(received) if (received is not None and received > 0) else '',
            '到账日期': received_date, '到账依据': basis, '派生状态': state, '要处理': todo, '本地案件': '；'.join(cases),
        })
        item['_keys'] = {k for k in [item['编号'], tid, *refs, *invoice_nos, *all_serials, *dead, *cases,
                                     *[c['claim_id'] for c in claims], *[p['payment_id'] for p in pays]] if k}
        item['_keys'].update(f'{p["_home"]}:payment:{p["payment_id"]}' for p in pays)
        item['_keys'].update(f'{c["_home"]}:claim:{c["claim_id"]}' for c in claims)
        item['_keys'].update(f'{item["存放处"]}:invoice:{n}' for n in invoice_nos if n)
        item['_keys'].add(f'{item["存放处"]}:{link_kind}:{item["编号"]}')
        item['_serials'] = live
        item['_canceled_serials'] = dead
        item['_school_row'] = school_row
        item['本地状态原文'] = local_status
        item['_local_status'] = local_status
        item['_ai_stage'] = ai_stage
        item['_has_invoice'] = bool(invoice_nos)
        item['_invoice_status'] = invoice_status
        item['_route'] = route
        used_payments.update((p['_home'], p['payment_id']) for p in pays)
        used_invoices.update((item['存放处'], n) for n in invoice_nos if n)
        item['核减金额'] = '0.00'
        item['currency'] = item.get('currency') or pay.get('currency') or 'CNY'
        items.append(item)
        return item

    for e in view['ai_expenses']:
        pids = [p for p in (e.get('payment_ids') or '').split(';') if p]
        pays = payment_rows(e['_home'], pids)
        invoice_nos = [n for n in (e.get('invoice_ids') or '').split(';') if n] or ([e['invoice_ref']] if e.get('invoice_ref') else [])
        active_s, canceled_s, claim_amt, claim_rec = _extract_ai_claims(e.get('_claims') or {})
        estimate = money(e.get('estimate'))
        # 优先实报估计额 → 实付额 → 历史回执核定额（避免历史单明细缺金额）
        paid = money(e.get('_amount', e.get('paid')))
        chosen_amt = estimate if estimate is not None else (paid if paid is not None else claim_amt)
        refs = [r for r in (norm_ref(e.get('txn_ref', '')), norm_ref(e.get('order_ref', ''))) if r]
        rec_val = money(e.get('received'))
        if (rec_val is None or rec_val == 0) and claim_rec is not None:
            rec_val = claim_rec
        # AI台账的 estimate / paid / 历史回执核定额均已折算为人民币；currency 列仅表示外币原币（docs/AI费用台账.md）
        item = {'类别': 'AI费用', '编号': e['expense_id'], '存放处': e['_home'], '经费归属': e.get('project', ''),
                'currency': 'CNY', 'original_currency': e.get('currency', ''), 'original_amount': e.get('original_amount', ''),
                '说明': f'{e.get("vendor", "")} {e.get("service", "")}'.strip(), '使用人': e.get('user', ''),
                '付款人': e.get('_payer') or e.get('payer', ''), '金额': fmt_money(chosen_amt),
                '付款日期': e.get('pay_date', ''), '收款人': e.get('payee', ''), '交易号或订单号': '；'.join(refs)}
        built = finish(item, pays, invoice_nos, claims_for_invoices(e['_home'], invoice_nos), active_s,
                       canceled_serials=canceled_s,
                       ai_stage=e.get('finance_stage', ''), received=rec_val,
                       received_date=e.get('received_date', ''), invoice_status=e.get('invoice_status', ''),
                       local_status=e.get('progress', ''),
                       route=e.get('route', ''), link_kind='ai_expense')
        _apply_scope(built, e)
        built['_keys'].update(refs)
        ai_by_home_id[(e['_home'], e['expense_id'])] = built
        amt_str = fmt_money(chosen_amt)
        for pid in pids:
            ai_by_home_pay[(e['_home'], pid, amt_str)].append(built)
        for r in refs:
            if len(r) >= 12 and amt_str:
                ai_by_ref_amt[(r, amt_str)].append(built)

    for d in view['draft_expenses']:
        pays = payment_rows(d['_home'], [d['payment_id']] if d.get('payment_id') else [])
        amt_str = fmt_money(money(d.get('_amount', d.get('amount'))))
        # 归并0：同一存放处相同expense_id的AI费用与待报费用是同一条台账投影（跨存放处同名保持隔离）
        same_home_target = ai_by_home_id.get((d['_home'], d['expense_id']))
        invoice_nos = sorted({n for p in pays for n in ix.inv_by_payment[p['_home'], p['payment_id']]})
        if same_home_target is not None:
            same_home_target['_keys'].add(d['expense_id'])
            same_home_target['_keys'].add(f'{d["_home"]}:draft_expense:{d["expense_id"]}')
            same_home_target['_keys'].update(f'{p["_home"]}:payment:{p["payment_id"]}' for p in pays)
            if d.get('payment_id'):
                same_home_target['_keys'].add(d['payment_id'])
            used_payments.update((p['_home'], p['payment_id']) for p in pays)
            same_home_target['_keys'].update(invoice_nos)
            same_home_target['_keys'].update(f'{d["_home"]}:invoice:{n}' for n in invoice_nos)
            same_home_target['发票'] = '；'.join(sorted(set(filter(None, same_home_target['发票'].split('；'))) | set(invoice_nos)))
            used_invoices.update((d['_home'], n) for n in invoice_nos)
            _apply_scope(same_home_target, d)
            continue
        # 归并1：同一存放处、同一付款ID、同金额的AI费用与待报费用是同一笔钱的两个记录
        candidates = ai_by_home_pay.get((d['_home'], d.get('payment_id'), amt_str), [])
        if not candidates and amt_str:
            candidates = [i for ref in _extract_draft_refs(d, pays) for i in ai_by_ref_amt.get((ref, amt_str), [])]
        distinct = {(i['存放处'], i['编号']): i for i in candidates}
        alias_target = next(iter(distinct.values())) if len(distinct) == 1 else None
        if alias_target and any(p.get('_payer') and alias_target.get('付款人') and
                                p['_payer'] != alias_target['付款人'] for p in pays):
            alias_target = None
        if alias_target is not None:
            _apply_scope(alias_target, d)
            alias_target['_keys'].add(d['expense_id'])
            alias_target['_keys'].add(f'{d["_home"]}:draft_expense:{d["expense_id"]}')
            alias_target['_keys'].update(f'{p["_home"]}:payment:{p["payment_id"]}' for p in pays)
            if d.get('payment_id'):
                alias_target['_keys'].add(d['payment_id'])
            used_payments.update((p['_home'], p['payment_id']) for p in pays)
            continue

        text = f'{d.get("invoice_status", "")} {d.get("description", "")} {d.get("status", "")}'
        invoice_nos = sorted(set(invoice_nos) | set(INVOICE20.findall(text)))
        item = {'类别': '待报费用', '编号': d['expense_id'], '存放处': d['_home'], '经费归属': '',
                'currency': d.get('currency', ''), '说明': d.get('description', ''), '使用人': '', '付款人': '', '金额': amt_str,
                '付款日期': d.get('date', '')}
        finish(item, pays, invoice_nos, claims_for_invoices(d['_home'], invoice_nos), SERIAL.findall(text),
               invoice_status=d.get('invoice_status', ''),
               local_status=d.get('status', ''),
               link_kind='draft_expense')
        _apply_scope(item, d)

    for inv in view['invoices']:
        no = inv.get('invoice_no', '')
        if not no or (inv['_home'], no) in used_invoices:
            continue
        pay_keys = ix.pay_by_invoice.get((inv['_home'], no), set())
        pays = [ix.payments[k] for k in sorted(pay_keys) if k in ix.payments]
        item = {'类别': '发票（无费用行）', '编号': no, '存放处': inv['_home'], '经费归属': '',
                '说明': f'{inv.get("seller", "")} {inv.get("item", "")}'.strip(), '使用人': '', '付款人': '',
                '金额': fmt_money(inv['_amount']), '付款日期': ''}
        finish(item, pays, [no], claims_for_invoices(inv['_home'], [no]), [], local_status=inv.get('current_status', ''),
               link_kind='invoice')

    for (home, pid), p in ix.payments.items():
        if (home, pid) in used_payments:
            continue
        item = {'类别': '付款（未归费用）', '编号': pid, '存放处': home, '经费归属': '', '说明': (p.get('note') or '')[:60],
                '使用人': '', '付款人': p.get('_payer', ''), '金额': fmt_money(money(p.get('_amount', p.get('amount')))), '付款日期': p.get('date', '')}
        finish(item, [p], sorted(ix.inv_by_payment.get((home, pid), set())), [], [])

    # 银行到账守恒分摊：每张单的本人入账总额最多按实际入账额分配到本人在该单的明细项，不再“见一笔就全填满”
    for item in items:
        if not item.get('_scope_state'):
            _apply_scope(item, {'description': item['说明'], 'status': item['本地状态原文']})
    _apply_bank_settlements_conservatively(ix, items, rules)
    for item in items:
        amount = money(item['金额'])
        balance = (amount - (money(item['已到账']) or 0) - (money(item['核减金额']) or 0)) if amount is not None else None
        if item.get('_scope_state'):
            balance = None if item['_scope_state'] == '条件待核' else Decimal(0)
        item['未到账'] = fmt_money(max(Decimal(0), balance)) if balance is not None else ''
    for affected, problem in payment_overages(items, ix.payments):
        for item in affected:
            item['要处理'] = '；'.join(filter(None, (item['要处理'], problem)))
            item.setdefault('_payment_overages', []).append(problem)
    return items


def payment_overages(items, payments):
    """检查共享付款能否覆盖所有明示费用。多付款费用允许在所列付款间重新分摊；币种不符单列告警不静默跳过。"""
    limits = {f'{h}:payment:{pid}': (p.get('currency') or 'CNY', money(p.get('_amount', p.get('amount'))))
              for (h, pid), p in payments.items()}
    amounts, choices, references = {}, {}, defaultdict(list)
    mismatches = []
    for i, item in enumerate(items):
        if item['类别'] not in ('AI费用', '待报费用'):
            continue
        all_keys = sorted(k for k in item['_keys'] if k in limits)
        keys = [k for k in all_keys if limits[k][0] == item['currency']]
        bad_cur = [k for k in all_keys if limits[k][0] != item['currency']]
        if bad_cur and not keys:
            mismatches.append(([item], f'{item["编号"]}：费用币种{item["currency"]}与关联付款{bad_cur[0]}币种{limits[bad_cur[0]][0]}不符，无法核对付款容量'))
            continue
        amount = money(item['金额'])
        if not keys or not amount or amount < 0 or any(limits[k][1] is None for k in keys):
            continue
        amounts[i], choices[i] = amount, keys
        for key in keys:
            references[key].append(i)

    yield from mismatches
    # 增广路径：费用可用付款余额，也可经反向边将先前费用改由另一笔关联付款覆盖。
    # 这里只判断是否存在守恒分摊，不把试算写成正式付款分配。
    sink = object()
    residual = defaultdict(dict)
    for i, keys in choices.items():
        if all(len(references[k]) == 1 for k in keys):
            continue
        for k in keys:
            residual[i][k] = amounts[i]
            residual[k].setdefault(sink, max(Decimal(0), limits[k][1]))
        remaining = amounts[i]
        while remaining:
            parents = {i: None}
            queue = deque([i])
            while queue and sink not in parents:
                current = queue.popleft()
                for neighbor, capacity in residual[current].items():
                    if capacity > 0 and neighbor not in parents:
                        parents[neighbor] = current
                        queue.append(neighbor)
            if sink not in parents:
                expenses = [idx for idx in parents if isinstance(idx, int)]
                keys = sorted(k for k in parents if isinstance(k, str))
                declared = sum(amounts[idx] for idx in expenses)
                paid = sum(limits[k][1] for k in keys)
                yield [items[idx] for idx in expenses], (
                    f'单笔付款重复超额分配 {", ".join(keys)}：费用{declared}，实付{paid} {items[i]["currency"]}')
                break
            edges = []
            node = sink
            while node != i:
                parent = parents[node]
                edges.append((parent, node))
                node = parent
            delta = min(remaining, *(residual[a][b] for a, b in edges))
            for a, b in edges:
                residual[a][b] -= delta
                residual[b][a] = residual[b].get(a, Decimal(0)) + delta
            remaining -= delta


def _apply_bank_settlements_conservatively(ix: Index, items: list[dict], rules: dict) -> None:
    balances = {}
    for serial, rows in ix.settlements.items():
        if not serial:
            continue
        for row in rows:
            manual = row['basis'].startswith('人工')
            payee = row.get('payee')
            if row.get('evidence_level') in ('pending', 'cancelled', 'bank_share_pending') or not payee or (payee != ix.owner and not manual):
                continue
            amount = money(row.get('received_amount'))
            if amount is None:
                continue
            group = balances.setdefault(
                (serial, payee),
                {'cash': Decimal(0), 'deduction': Decimal(0), 'date': '', 'manual': False, 'fids': []},
            )
            group['cash'] += amount
            group['date'] = max(group['date'], day(row.get('received_at', '')))
            group['manual'] |= manual
            if row.get('flow_id'):
                group['fids'].append(row['flow_id'])
            group['deduction'] += money(row.get('deduction_amount')) or Decimal(0)
    for item in items:
        if item.get('_scope_state'):
            continue
        who = item.get('收款人') or item.get('付款人')
        group = next((balances[s,who] for s in item['_serials'] if (s,who) in balances),None)
        exp = money(item.get('金额'))
        if not group or exp is None or exp <= 0:
            continue
        alloc = min(exp, group['cash'])
        group['cash'] -= alloc
        deduction = min(exp - alloc, group['deduction'])
        group['deduction'] -= deduction

        item['已到账'] = fmt_money(alloc)
        item['到账日期'] = group['date']
        fids = ';'.join(dict.fromkeys(group['fids']))
        item['到账依据'] = '人工确认' if group['manual'] else (f'银行入账（{fids}）' if fids else '银行入账')
        state, todo = _derive_item(
            ix,
            item['_school_row'],
            item['_local_status'],
            item['_ai_stage'],
            item['_has_invoice'],
            item['_invoice_status'],
            item['_route'],
            alloc,
            exp,
            item['_serials'],
            rules,
        )
        if deduction:
            item['_deduction'] = deduction
            item['核减金额'] = fmt_money(deduction)
            item['到账依据'] += f'；审核核减{fmt_money(deduction)}元'
            if alloc + deduction == exp:
                state, todo = '已核减结清', ''
        item['派生状态'],item['要处理'] = state,todo


# ---------- 报销单 ----------

def build_claims(ix: Index, items: list[dict], rules: dict) -> list[dict]:
    serials = set(ix.school) | set(ix.cases_by_serial)
    serials |= {c['form_no'] for c in ix.view['claims'] if c.get('form_no')}
    for item in items:
        serials.update(item['_serials'])
    local_by_serial = defaultdict(list)
    for c in ix.view['claims']:
        if c.get('form_no'):
            local_by_serial[c['form_no']].append(c)
    items_by_serial = defaultdict(list)
    for item in items:
        for s in item['_serials']:
            items_by_serial[s].append(item)
    rows = []
    for serial in sorted(serials):
        school = ix.school.get(serial)
        cases = ix.cases_by_serial.get(serial, [])
        case = cases[0] if cases else None
        locals_ = local_by_serial.get(serial, [])
        amount = money((school or {}).get('total_amount')) or (case or {}).get('amount') or \
            (locals_[0]['_amount'] if locals_ else None)
        if case and case['payees']:
            split = '；'.join(f'{p["name"]} {fmt_money(p["amount"])}' for p in case['payees'])
        else:
            split = (school or {}).get('payees', '')
        if serial in ix.cancelled:
            state, issue = '已撤销', ''
        elif school:
            state, flag = state_of(school, rules)
            issue = school['status_name'] if flag else ''
        elif locals_:
            state, issue = local_state(locals_[0].get('status', '')), ''
        else:
            state, issue = '有单号未见学校状态', '学校单据回执里没有这张单'
        detail = items_by_serial.get(serial, [])

        # 按收款人逐人比较应收与实收，守恒判断是否真正全部到账
        settle_rows = ix.settlements.get(serial, [])
        received_desc: dict[str, str] = {}
        expected_by_payee: dict[str, Decimal | None] = {}
        received_by_payee: dict[str, Decimal] = defaultdict(lambda: Decimal('0'))
        cuts = defaultdict(Decimal)
        for s in settle_rows:
            p = s['payee']
            exp_p = money(s.get('expected_amount'))
            if exp_p is not None:
                expected_by_payee[p] = exp_p
            elif p not in expected_by_payee:
                expected_by_payee[p] = None
            if s.get('evidence_level') == 'pending' and s.get('basis', '').startswith('人工'):
                received_desc.setdefault(p, f'{p} 人工分配待核')
                continue
            rec_p = money(s.get('received_amount'))
            if rec_p is not None and rec_p > 0:
                received_by_payee[p] += rec_p
                received_desc[p] = f'{p} 已入账{fmt_money(received_by_payee[p])}'
            elif p not in received_desc:
                received_desc[p] = f'{p} 学校已付'
            if money(s.get('deduction_amount')):
                cut = money(s['deduction_amount'])
                cuts[p] += cut
        for payee, cut in cuts.items():
            received_desc[payee] += f'，审核核减{fmt_money(cut)}'
        deductions = sum(cuts.values(), Decimal(0))
        total_rec = sum(received_by_payee.values(), Decimal('0'))
        if state == '学校已付款' and expected_by_payee:
            all_confirmed = all(
                (received_by_payee[p] + cuts[p] == exp_p if exp_p is not None else False)
                for p, exp_p in expected_by_payee.items()
            )
            any_short = any(
                0 < received_by_payee[p] + cuts[p] < exp_p
                for p, exp_p in expected_by_payee.items() if exp_p is not None
            )
            single_payee_short = (
                len(expected_by_payee) == 1 and total_rec > 0 and amount is not None and total_rec < amount
            )
            if all_confirmed and (total_rec + deductions == amount if amount is not None else
                                  all(v is not None for v in expected_by_payee.values())):
                state = '已核减结清' if deductions else '已到账'
            elif any_short or single_payee_short:
                state = '部分到账'
                if not issue:
                    issue = f'已核到账{fmt_money(total_rec)}，单据{fmt_money(amount)}'

        if state == '已撤销' or not detail:
            diff, detail_amount = '', None
        elif any(money(i['金额']) is None for i in detail):
            diff, detail_amount = '明细缺金额', None
        else:
            detail_amount = sum((money(i['金额']) for i in detail), Decimal('0'))
            diff = fmt_money(amount - detail_amount) if amount is not None and amount != detail_amount else ''
        rows.append({
            '学校单号': serial, '本地案件': '；'.join(c['case_id'] for c in cases) or (school or {}).get('case_ids', ''),
            '本地报销单': '；'.join(f'{c["_home"]}:{c["claim_id"]}' for c in locals_),
            '类型': (school or {}).get('bill_type', ''), '申请日期': (school or {}).get('req_date') or next((c['application_date'] for c in locals_ if c.get('application_date')), ''),
            '经费卡': (school or {}).get('fund_code', '') or '；'.join((case or {}).get('funding', [])),
            '摘要': (school or {}).get('abstract', '') or (case or {}).get('title', '') or
                    (locals_[0].get('summary', '') if locals_ else ''),
            '申请人': (school or {}).get('applicant', ''), '办理账号': (school or {}).get('account', '') or (case or {}).get('account', ''),
            '已到账': fmt_money(total_rec), '核减金额': fmt_money(deductions),
            '未到账': fmt_money(max(Decimal(0), amount - total_rec - deductions)) if amount is not None else '',
            '申报额': fmt_money(amount), '收款分配': split, '学校状态': (school or {}).get('status_name', ''),
            '派生状态': state, '审批完成日': (school or {}).get('approved_at', ''),
            '学校付款日': (school or {}).get('voucher_date', '') if school and '支付完成' in school['status_name'] else '',
            '到账情况': '；'.join(received_desc.values()), '本地明细笔数': str(len(detail)) if detail else '',
            '本地明细金额': fmt_money(detail_amount), '明细差额': diff, '要处理': issue,
            '状态观测时间': (school or {}).get('observed_at', ''),
            '_keys': {serial, *[c['case_id'] for c in cases], *[f'{c["_home"]}:claim:{c["claim_id"]}' for c in locals_]},
        })
    for c in ix.view['claims']:
        if c.get('form_no'):
            continue
        status = c.get('status', '')
        rows.append({'学校单号': '', '本地案件': '', '本地报销单': f'{c["_home"]}:{c["claim_id"]}', '类型': '',
                     '申请日期': c.get('application_date', ''), '经费卡': c.get('fund_id', ''), '摘要': c.get('summary', ''),
                     '申请人': '', '办理账号': '', '申报额': fmt_money(c['_amount']), '收款分配': '', '学校状态': '',
                     '派生状态': local_state(status), '核减金额': '0.00', '未到账': '',
                     '审批完成日': '', '学校付款日': '', '到账情况': '', '本地明细笔数': '', '本地明细金额': '', '明细差额': '',
                     '要处理': '' if '报销' in status or '到账' in status else '本地报销单没有学校单号',
                     '状态观测时间': '', '_keys': {c['claim_id'], f'{c["_home"]}:claim:{c["claim_id"]}'}})
    return rows


# ---------- 到账（支持D/X两类凭证号＋剔除奖助劳务＋双侧唯一） ----------

NON_REIMB_SCHOOL_WORDS = ('奖学金', '助学金', '困难补助', '国家资助', '励志奖', '劳务', '稿酬', '助研', '助教', '津贴')


def _is_reimb_school_inflow(flow: dict, school_names: list[str]) -> bool:
    """只把真正的报销入账纳入结算候选，排除奖助学金与劳务稿酬。"""
    if flow.get('direction') != '收入' or flow.get('dup_of'):
        return False
    cls = flow.get('classification', '')
    if cls in {'奖助学金', '劳务稿酬'}:
        return False
    if cls == '报销到账' and flow.get('counterparty') in (None, '', '学校'):
        return True
    if not any(n in (flow.get('counterparty') or '') for n in school_names):
        return False
    txt = f'{flow.get("description", "")} {flow.get("note", "")}'
    return not any(w in txt for w in NON_REIMB_SCHOOL_WORDS)


def bill_limit(row):
    for field in ('bill_total_amount', 'total_amount', 'voucher_amount'):
        total = money(row.get(field))
        if total is not None:
            return total
    return None


def _shares(row, cases):
    names = list(dict.fromkeys(filter(None, row.get('payees', '').split('；'))))
    # More than one case can describe the very same payout.
    splits = []
    for case in cases:
        split = {}
        for p in case.get('payees', []):
            name, amount = p['name'], money(p.get('amount'))
            if not name:
                continue
            previous = split.get(name, Decimal(0))
            split[name] = None if amount is None or previous is None else previous + amount
        if split and split not in splits:
            splits.append(split)
    if len(splits) == 1 and (not names or set(names) == set(splits[0])):
        return splits[0]
    total = money(row.get('total_amount'))
    if total is None:
        total = money(row.get('voucher_amount'))
    return {n: total if len(names) == 1 else None for n in names}


def settle_with_allocations(school_rows, cases, flows, existing, config, rules):
    owner = config.get('owner', '')
    cancelled = {sn for c in cases for sn in c.get('cancelled_serials', [])}
    cases_by_sn = defaultdict(list)
    for c in cases:
        cases_by_sn[c.get('serial')].append(c)
    targets, vouchers, voucher_serials = {}, defaultdict(list), defaultdict(set)
    for row in merge_observations(school_rows):
        sn = row['serial_no']
        status = row.get('status_name', '')
        if sn in cancelled or '支付完成' not in status or any(w in status for w in ('未支付', '待支付', '撤销', '取消', '退回', '挂起', '草稿')):
            continue
        key = voucher_key_of_claim(row.get('voucher_no', ''))
        if key:
            voucher_serials[key].add(sn)
        for name, share in _shares(row, cases_by_sn[sn]).items():
            target = (sn, name)
            targets[target] = (row, share)
            if name == owner and key:
                vouchers[key].append(target)

    bank = {f['flow_id']: f for f in flows if _is_reimb_school_inflow(f, rules.get('school_names') or SCHOOL_NAMES)}
    used, covered = defaultdict(Decimal), defaultdict(Decimal)
    bill_used = defaultdict(Decimal)
    manual_targets, manual_only, reserved = set(), set(), set()
    allocations, out, review = [], [], []
    flows_by_id = {f['flow_id']: f for f in flows}

    def allocate(s, fid, cash, cut, basis, source, at):
        a = dict(allocation_id=stable_id('AL', s['settlement_id'], fid), flow_id=fid, serial_no=s['serial_no'],
                 payee=s['payee'], allocated_amount=fmt_money(cash), deduction_amount=fmt_money(cut),
                 currency='CNY', evidence_basis=basis, source=source, at=at, note=s.get('note', ''))
        allocations.append(a)
        bill_used[s['serial_no']] += cash + cut
        covered[s['serial_no'], s['payee']] += cash + cut
        if fid:
            used[fid] += cash
        return a['allocation_id']

    manual = sorted((dict(s) for s in existing if s.get('basis', '').startswith('人工')),
                    key=lambda s: s['settlement_id'])
    for s in manual:
        target = (s['serial_no'], s['payee'])
        fid = s.get('flow_id', '')
        if s['serial_no'] in cancelled:
            s.update(evidence_level='pending', allocation_ids='', school_status='已撤销')
            out.append(s)
            continue
        reserved.update(filter(None, fid.split(';')))
        manual_targets.add(target)
        if not fid:
            manual_only.add(target)
        cash = money(s.get('received_amount'))
        expected = money(s.get('expected_amount'))
        if expected is None:
            expected = targets.get(target, ({}, None))[1]
        cut = money(s.get('deduction_amount') or '0')
        if not s.get('deduction_amount') and s.get('note') == '审核核减' and expected is not None and cash is not None:
            cut = max(Decimal(0), expected - cash)
        row = targets.get(target, ({}, None))[0]
        total = bill_limit(row)
        f = flows_by_id.get(fid, {})
        if (any(v is None or v < 0 or v != v.quantize(Decimal('.01')) for v in (cash, cut)) or
                (total is not None and bill_used[target[0]] + cash + cut > total) or
                (expected is not None and covered[target] + cash + cut > expected) or
                (fid and (not f or f.get('direction') != '收入' or f.get('dup_of')
                          or f.get('revision_status') == 'conflict'
                          or (f.get('currency') or 'CNY') != 'CNY' or
                          f.get('holder') not in ('', None, s['payee']) or
                          used[fid] + cash > (money(f.get('amount')) or Decimal(0))))):
            review.append(dict(flow_id=fid, problem='人工分配证据或余额冲突', targets=[s['serial_no']]))
            manual_only.add(target)
            s.update(allocation_ids='', evidence_level='pending')
        else:
            aid = allocate(s, fid, cash, cut, 'manual_confirmed', s['basis'], s.get('received_at', ''))
            s.update(allocation_ids=aid, deduction_amount=fmt_money(cut), evidence_level='manual_confirmed')
        out.append(s)

    exact, weak, inverse = defaultdict(list), defaultdict(list), defaultdict(list)
    for fid, f in sorted(bank.items()):
        if fid in reserved or (f.get('currency') or 'CNY') != 'CNY' or f.get('holder') not in (None, '', owner):
            continue
        keys = voucher_keys(f)
        if f.get('revision_status') == 'conflict':
            candidates = vouchers.get(next(iter(keys)), ()) if len(keys) == 1 else ()
            review.append(dict(flow_id=fid, problem='银行入账流水存在修订冲突，待核清后再确认实收',
                               targets=sorted({sn for sn, _ in candidates})))
            continue
        if keys:
            candidates = vouchers.get(next(iter(keys)), ()) if len(keys) == 1 else ()
            shared_unknown = len(candidates) == 1 and targets[candidates[0]][1] is None and len(voucher_serials[next(iter(keys))]) > 1
            if len(candidates) == 1 and candidates[0] not in manual_only and not shared_unknown:
                exact[candidates[0]].append(f)
            elif shared_unknown or len(keys) > 1 or len(candidates) > 1:
                review.append(dict(flow_id=fid, problem='凭证匹配不唯一', targets=sorted(sn for sn, _ in candidates)))
            continue
        for target, (row, share) in targets.items():
            if target in manual_only or target[1] != owner or share is None or money(f['amount']) != share - covered[target]:
                continue
            start, end = parse_time(day(row.get('voucher_date'))), parse_time(day(f.get('occurred_at')))
            if start and end and 0 <= (end-start).days <= 10:
                weak[target].append(f)
                inverse[fid].append(target)
            elif not (start and end) or end < start:
                review.append(dict(flow_id=fid, problem='凭证日期缺失或晚于入账', targets=[target[0]]))

    for target, (row, share) in sorted(targets.items()):
        if target in manual_targets and not (exact[target] or weak[target]):
            continue
        sn, payee = target
        s = dict(settlement_id=stable_id('ST', sn, payee), serial_no=sn, claim_ref=row.get('case_ids', ''),
                 bill_total_amount=fmt_money(bill_limit(row)), payee=payee, expected_amount=fmt_money(share), school_status=row['status_name'],
                 school_observed_at=row.get('observed_at', ''), voucher_date=row.get('voucher_date', ''),
                 flow_id='', received_amount='', received_at='', basis='学校支付完成', source=row.get('source', ''),
                 note='', allocation_ids='', deduction_amount='', evidence_level='pending' if payee == owner else 'school_paid_other')
        hits = exact.get(target, [])
        basis = '银行入账（凭证号）'
        if not hits and weak[target]:
            if len(weak[target]) == 1 and sum(not exact.get(t) for t in inverse[weak[target][0]['flow_id']]) == 1:
                hits, basis = weak[target], '银行入账（金额和日期双侧唯一）'
            else:
                for f in weak[target]:
                    review.append(dict(flow_id=f['flow_id'], problem='同额日期匹配不唯一', targets=[sn]))
        amounts = [money(f['amount']) for f in hits]
        total = bill_limit(row)
        voucher = money(row.get('voucher_amount'))
        if hits and (any(v is None or v <= 0 or v != v.quantize(Decimal('.01')) for v in amounts) or
                     (total is not None and sum(amounts) + bill_used[sn] > total) or
                     (share is None and total is None) or
                     (share is None and voucher is not None and sum(amounts) > voucher) or
                     (share is not None and sum(amounts) + covered[target] > share)):
            review.extend(dict(flow_id=f['flow_id'], problem='凭证分配超应收或金额无效', targets=[sn]) for f in hits)
            hits = []
        if hits:
            cash = sum(amounts)
            level = 'bank_partial' if share is not None and share != cash + covered[target] else 'bank_exact'
            if share is None:
                level = 'bank_share_pending'
            ids = [allocate(s, f['flow_id'], value, Decimal(0), level, f.get('source_id', ''), f['occurred_at'])
                   for f, value in zip(hits, amounts)]
            s.update(flow_id=';'.join(f['flow_id'] for f in hits), allocation_ids=';'.join(ids),
                     received_amount=fmt_money(cash), received_at=max(f['occurred_at'] for f in hits),
                     basis=basis, evidence_level=level)
        out.append(s)

    for fid, f in sorted(bank.items()):
        if used[fid] >= (money(f['amount']) or Decimal(0)):
            continue
        out.append(dict(settlement_id=stable_id('ST', 'flow', fid), serial_no='', payee=owner,
                        expected_amount='', flow_id=fid, received_amount=fmt_money((money(f['amount']) or Decimal(0))-used[fid]),
                        received_at=f['occurred_at'], basis='银行入账（本人清单里没有这张单）',
                        source=f.get('source_id', ''), evidence_level='bank_unmatched', note='',
                        claim_ref='', school_status='', school_observed_at='', voucher_date=''))
    report = analyze_school_inflows(flows, school_rows, out, allocations, school_names=rules.get('school_names') or SCHOOL_NAMES)
    report['pending_review'] = review
    return out, allocations, report


def settle(school_rows, cases, flows, existing, config, rules):
    return settle_with_allocations(school_rows, cases, flows, existing, config, rules)[0]


# ---------- 应收与成员往来 ----------

def build_receivables(items: list[dict], settlements: list[dict], flows: list[dict], config: dict, allocations=None) -> list[dict]:
    """按人汇总报销应收/已收/未收、待建单额，以及成员代垫/结清往来。"""
    owner = config.get('owner', '')
    stats: dict[tuple[str, str], dict] = defaultdict(lambda: {
        'filed': Decimal('0'), 'received': Decimal('0'), 'deduction': Decimal('0'), 'pending_file': Decimal('0'),
        'count': 0, 'advance_diff': Decimal('0'), 'member_transfer_net': Decimal('0'), 'notes': set(),
    })
    expected = {}
    for s in settlements:
        amount = money(s.get('expected_amount'))
        if s.get('school_status') != '已撤销' and s.get('serial_no') and s.get('payee') and amount is not None:
            expected[s['serial_no'], s['payee'], s.get('currency') or 'CNY'] = amount
    for (_, payee, currency), amount in expected.items():
        stats[payee, currency]['filed'] += amount
    if allocations is None:
        # settle() compatibility: only verified materialized allocations carry ids.
        allocations = [dict(s, allocated_amount=s.get('received_amount')) for s in settlements if s.get('allocation_ids')]
    for a in allocations:
        if not a.get('serial_no') or not a.get('payee'):
            continue
        st = stats[a['payee'], a.get('currency') or 'CNY']
        if (a.get('evidence_basis') or a.get('evidence_level')) == 'bank_share_pending':
            st['notes'].add(f'{a["serial_no"]} 银行入账{a.get("allocated_amount")}，个人份额待核')
            continue
        st['received'] += money(a.get('allocated_amount')) or Decimal(0)
        st['deduction'] += money(a.get('deduction_amount')) or Decimal(0)
    for it in items:
        state = it.get('派生状态', '')
        if it.get('_scope_state') or it.get('_payment_overages') or state in {'历史查重', '已撤销', '原单已撤销', '内部调整', '自付不报', '学校对公', '条件待核'}:
            continue
        amt = money(it.get('金额')) or Decimal('0')
        payee = (it.get('收款人') or it.get('付款人') or '').strip()
        payer = (it.get('付款人') or '').strip()
        if not payee or '；' in payee:
            continue
        currency = it.get('currency') or 'CNY'
        st = stats[payee, currency]
        st['count'] += 1
        if state in {'缺票', '待开票', '有票未建单'}:
            st['pending_file'] += amt
        elif not any((sn, payee, currency) in expected for sn in it.get('_serials', [])):
            st['filed'] += amt
        # 垫付人与收款人不同时记录代收/垫付差额（正数表示本人替此人垫付或此人代本人收款）
        if owner and payer and payee and payer != payee:
            if payer == owner:
                stats[payee, currency]['advance_diff'] += amt
                stats[payee, currency]['notes'].add(f'本人垫付、打给{payee}')
            elif payee == owner:
                stats[payer, currency]['advance_diff'] -= amt
                stats[payer, currency]['notes'].add(f'{payer}垫付、打给本人')

    # 汇总“成员结清”流水（正数=成员转给本人，负数=本人转给成员）
    for f in flows:
        if f.get('classification') != '成员结清' or f.get('dup_of'):
            continue
        amt = money(f.get('amount')) or Decimal('0')
        cp = (f.get('counterparty') or '').strip()
        for person, currency in list(stats):
            if currency != (f.get("currency") or "CNY"):
                continue
            if person != owner and person in cp:
                if f.get('direction') == '收入':
                    stats[person, currency]['member_transfer_net'] += amt
                elif f.get('direction') == '支出':
                    stats[person, currency]['member_transfer_net'] -= amt
                break

    rows = []
    for (person, currency), st in sorted(stats.items(), key=lambda kv: (kv[0][0] != owner, -kv[1]['filed'] - kv[1]['pending_file'])):
        unreceived = max(st['filed'] - st['received'] - st['deduction'], Decimal('0'))
        rows.append({
            '人员': person, '币种': currency, '审核核减': fmt_money(st['deduction']),
            '已申报或已交出应收': fmt_money(st['filed']),
            '已到账': fmt_money(st['received']),
            '未到账余额': fmt_money(unreceived),
            '待建单或待开票': fmt_money(st['pending_file']),
            '涉单笔数': str(st['count']),
            '涉本人垫付代收差额': fmt_money(st['advance_diff']) if st['advance_diff'] else '',
            '成员结清净转入': fmt_money(st['member_transfer_net']) if st['member_transfer_net'] else '',
            '备注': '；'.join(sorted(st['notes'])),
        })
    return rows


# ---------- 追溯 ----------

def trace(items, claims, flows, links, key, *, orders=(), order_links=(), allocations=(), school_inflows=(),
          settlements=(), payments=()):
    key = norm_ref(key)
    if not key:
        from .store import FlowError
        raise FlowError('追溯编号不能为空')

    def target(link):
        return ':'.join(link[k] for k in ('target_home', 'target_kind', 'target_id'))

    def has(row, fields):
        return any(key == row.get(k) for k in fields)

    flow_ids = {f['flow_id'] for f in flows if has(f, ('flow_id', 'txn_ref', 'merchant_order_ref', 'platform_order_ref'))}
    order_ids = {o['order_id'] for o in orders if has(o, ('order_id', 'payment_ref', 'platform_order_ref', 'parent_order_ref'))}
    for ol in order_links:
        if ol['order_id'] in order_ids:
            flow_ids.add(ol['flow_id'])
    targets = {target(l) for l in links if l['flow_id'] in flow_ids}
    candidates = sorted({k for row in (*items, *claims) for k in row['_keys']
                         if k.count(':') >= 2 and k.split(':', 2)[2] == key})
    ambiguous = len(candidates) > 1
    if len(candidates) == 1:
        targets.add(candidates[0])
    serials = {a['serial_no'] for a in allocations if a['flow_id'] in flow_ids or a['allocation_id'] == key}
    direct_claims = [c for c in claims if (not ambiguous and key in c['_keys']) or c.get('学校单号') == key]
    serials.update(c['学校单号'] for c in direct_claims if c.get('学校单号'))
    targets.update(k for c in direct_claims for k in c['_keys'] if ':claim:' in k)
    item_hits = [i for i in items if targets.intersection(i['_keys']) or serials.intersection(i['_serials'])
                 or (not candidates and key in i['_keys'])]
    targets.update(k for i in item_hits for k in i['_keys'] if k.count(':') >= 2)
    serials.update(sn for i in item_hits for sn in i['_serials'])
    claim_hits = [c for c in claims if c in direct_claims or c['学校单号'] in serials or targets.intersection(c['_keys'])]
    allocation_hits = [a for a in allocations if a['serial_no'] in serials]
    flow_ids.update(a['flow_id'] for a in allocation_hits if a['flow_id'])
    flow_ids.update(l['flow_id'] for l in links if target(l) in targets)
    order_ids.update(ol['order_id'] for ol in order_links if ol['flow_id'] in flow_ids)
    def strip(rows):
        return [{k: v for k, v in r.items() if not k.startswith('_')} for r in rows]
    payment_hits = [p for p in payments if f'{p["_home"]}:payment:{p["payment_id"]}' in targets]
    return dict(key=key, payments=strip(payment_hits), claims=strip(claim_hits), items=strip(item_hits), orders=[o for o in orders if o['order_id'] in order_ids],
                flows=[f for f in flows if f['flow_id'] in flow_ids], links=[l for l in links if l['flow_id'] in flow_ids],
                order_links=[ol for ol in order_links if ol['order_id'] in order_ids],
                settlement_allocations=allocation_hits, settlements=[s for s in settlements if s['serial_no'] in serials],
                school_inflows=[r for r in school_inflows if r['flow_id'] in flow_ids],
                ambiguous_targets=candidates if ambiguous else [], generated_at=now())
