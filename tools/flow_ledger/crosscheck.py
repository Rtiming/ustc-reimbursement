"""跨源核查与漏报销排查引擎。

核查四个独立信源，严格区分“无命中”“归档覆盖不足”“节点不可达”：
  1. 本地报销台账与案件（payments / ai_expenses / draft_expenses / ai_recharges / invoices / cases）
  2. 学校单据回执（学校单据.csv）
  3. 银行学校报销入账（settlements.csv 未对上学校单据的入账）
  4. 可选：只读SSH查询归档节点（由config.json的archive.host/root配置），仅返回不透明定位元数据
     （observation_id、channel、date、matched_terms、reimb_signal），严禁输出或落盘原始聊天正文。
"""
from __future__ import annotations

import json
from itertools import islice
import shlex
import subprocess
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from .store import day, extract_effective_merchant, fmt_money, money, norm_ref, now, parse_time, stable_id

HIGH_SIGNAL_CATEGORIES = {'科研与AI', '团学与活动', '差旅住宿'}
NON_DUP_SKIP_CLASSES = {'资金扣款重复', '内部转账', '还款', '投资理财', '退款'}

REMOTE_CHAT_CROSSCHECK = r'''
import json, sqlite3, sys
args = json.loads(sys.argv[1])
con = sqlite3.connect("file:" + args["db"] + "?mode=ro", uri=True)
win = con.execute("SELECT MIN(sent_at), MAX(sent_at), COUNT(*) FROM events").fetchone()
min_at, max_at, total_ev = win[0] or "", win[1] or "", win[2] or 0
reimb_words = ("报销", "发票", "科研", "经费", "实验室", "课题", "垫付", "支教", "团委", "学工", "收据", "已报")
results = {}
for cand in args["candidates"]:
    cid = cand["flow_id"]
    # trigram FTS5 索引要求词长>=3；用双引号转义避免特殊字符触发FTS语法错误
    terms = [t.strip() for t in cand["terms"] if len(t.strip()) >= 3][:3]
    if not terms:
        results[cid] = {"status": "miss", "hit_count": 0, "hits": []}
        continue
    if (min_at and cand["event_date"] < min_at[:10]) or (max_at and cand["event_date"] > max_at[:10]):
        results[cid] = {"status": "archive_gap", "hit_count": 0, "hits": []}
        continue
    fts_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
    try:
        rows = con.execute(
            "SELECT observation_id, channel, substr(sent_at, 1, 10), COALESCE(text, '') "
            "FROM events_fts WHERE events_fts MATCH ? AND sent_at >= ? AND sent_at <= ? "
            "ORDER BY sent_at DESC LIMIT 12",
            (fts_expr, cand["start_date"], cand["end_date"]),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    hits = []
    for obs_id, ch, sdate, body in rows:
        matched = [t for t in terms if t.lower() in body.lower()]
        reimb_sig = any(w in body for w in reimb_words)
        hits.append({
            "observation_id": obs_id,
            "channel": ch,
            "date": sdate,
            "matched_terms": matched,
            "reimb_signal": reimb_sig,
        })
    results[cid] = {"status": "hit" if hits else "miss", "hit_count": len(hits), "hits": hits[:5]}
print(json.dumps({
    "archive_window": [min_at, max_at],
    "total_events": total_ev,
    "results": results,
}, ensure_ascii=False))
'''


def _net_amounts(flows: list[dict]) -> dict[str, Decimal]:
    """每条有效支出的扣退净额。"""
    from .insights import refund_amounts, personal_net
    refunds = refund_amounts(flows)
    return {f['flow_id']: personal_net(f, refunds) for f in flows
            if f.get('direction') == '支出' and not f.get('dup_of')}


def _candidate_terms(flow: dict) -> list[str]:
    terms = []
    for raw in (flow.get('merchant_norm', ''), extract_effective_merchant(flow),
                flow.get('counterparty', ''), flow.get('description', '')):
        txt = (raw or '').strip()
        if not txt or txt in {'/', '消费', '商品', '转账', '普通消费', '二维码收款'}:
            continue
        # 取前12字符核心词，避免超长句子匹配不到
        core = txt.split('（')[0].split('(')[0].split('-')[0].strip()[:12]
        if len(core) >= 2 and core not in terms:
            terms.append(core)
    amt = fmt_money(money(flow.get('amount')))
    if amt and amt not in {'0.00'}:
        terms.append(amt.rstrip('0').rstrip('.') if amt.endswith('00') else amt)
    return terms[:4]


def _query_chat_archive(config: dict, candidates: list[dict]) -> dict:
    arc = config.get('archive') or {}
    host = str(arc.get('host') or '').strip()
    root = str(arc.get('root') or '').strip()
    if not host or not root:
        return {
            'status': 'unconfigured',
            'reason': '未在config.json配置archive.host与archive.root，已跳过归档元数据核查',
            'archive_window': ['', ''],
            'total_events': 0,
            'results': {},
        }
    if not candidates:
        return {'status': 'ok', 'archive_window': ['', ''], 'total_events': 0, 'results': {}}
    payload = []
    for f in candidates:
        dt = parse_time(f['occurred_at'][:19])
        if not dt:
            continue
        start_d = (dt - timedelta(days=30)).strftime('%Y-%m-%d')
        end_d = (dt + timedelta(days=60)).strftime('%Y-%m-%dT23:59:59Z')
        payload.append({
            'flow_id': f['flow_id'],
            'event_date': day(f['occurred_at']),
            'start_date': start_d,
            'end_date': end_d,
            'terms': _candidate_terms(f),
        })
    args = {'db': f'{root}/index/chat.db', 'candidates': payload}
    cmd = ['python3', '-c', REMOTE_CHAT_CROSSCHECK, json.dumps(args, ensure_ascii=False)]
    try:
        proc = subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', host,
             ' '.join(shlex.quote(c) for c in cmd)],
            capture_output=True, text=True, timeout=45,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {'status': 'unavailable', 'reason': f'连接归档节点{host}超时或失败：{exc}', 'results': {}}
    if proc.returncode != 0:
        return {'status': 'unavailable', 'reason': f'归档节点{host}返回错误码{proc.returncode}', 'results': {}}
    try:
        data = json.loads(proc.stdout or '{}')
        data['status'] = 'ok'
        return data
    except json.JSONDecodeError as exc:
        return {'status': 'unavailable', 'reason': f'归档节点返回JSON解析失败：{exc}', 'results': {}}


class HintIndex:
    def __init__(self, rows, date_field, amount_field):
        self.buckets = defaultdict(list)
        self.refs = defaultdict(set)
        self.rows = []
        for i, row in enumerate(rows):
            amt = money(row.get(amount_field))
            date = parse_time((row.get(date_field) or '')[:19])
            self.rows.append((row, amt, date.date() if date else None))
            if amt is not None:
                self.buckets[int(amt)].append(i)
            ref = norm_ref(row.get('txn_ref') or row.get('_ref', ''))
            if ref:
                self.refs[ref].add(i)

    def matches(self, amount, date, lo, hi, refs=()):
        strong = set()
        for ref in refs:
            strong.update(self.refs.get(ref, ()))
        ids = set(strong)
        k = int(amount)
        for bucket in (k - 1, k, k + 1):
            ids.update(self.buckets.get(bucket, ()))
        # 截断前恢复正本顺序，避免散列顺序改变前五条证据。
        for i in sorted(ids):
            row, amt, when = self.rows[i]
            if i in strong or (when and date and abs(amt - amount) <= 1 and lo <= (when - date).days <= hi):
                yield row, amt, i in strong


def _local_hints(flow, amount, date, indexes):
    refs = {norm_ref(flow.get(k)) for k in ('txn_ref', 'merchant_order_ref', 'platform_order_ref') if flow.get(k)}
    hints = []
    for index, source, label, key, date_key in indexes:
        for row, amt, strong in index.matches(amount, date, -15, 15, refs if source == 'payment' else ()):
            basis = (
                '编号一致' if strong else f'近额近日期（{label}{fmt_money(amt)}元/{day(row.get(date_key, ""))}）'
            )
            hints.append({'source': source, 'id': f'{row["_home"]}:{source}:{row[key]}', 'basis': basis})
            if len(hints) == 5:
                return hints
    return hints


def _school_hints(amount, date, index):
    return [
        {
            'serial_no': s['serial_no'],
            'req_date': s['req_date'],
            'amount': s['total_amount'],
            'abstract': s.get('abstract', ''),
            'status': s.get('status_name', ''),
        }
        for s, _, _ in islice(index.matches(amount, date, -5, 120), 5)
    ]


def _settlement_hints(amount, date, index):
    return [
        {
            'settlement_id': s['settlement_id'],
            'flow_id': s['flow_id'],
            'received_at': day(s['received_at']),
            'amount': s['received_amount'],
            'note': s.get('note', ''),
        }
        for s, _, _ in islice(index.matches(amount, date, 0, 180), 5)
    ]


def _detect_duplicate_suspects(flows: list[dict]) -> list[dict]:
    """检查跨账户/跨渠道未自动消重的同日同额支出（≥10元）。"""
    buckets = defaultdict(list)
    for f in flows:
        if f.get('direction') != '支出' or f.get('dup_of') or f.get('classification') in NON_DUP_SKIP_CLASSES:
            continue
        amt = money(f.get('amount'))
        if amt is None or amt < Decimal('10'):
            continue
        buckets[(day(f['occurred_at']), fmt_money(amt))].append(f)
    suspects = []
    for (d, a), group in sorted(buckets.items(), reverse=True):
        if len(group) < 2:
            continue
        channels = {f['channel'] for f in group}
        accounts = {f['account_id'] for f in group}
        # 同渠道不同笔消费很常见（比如一天两顿一样价的饭），重点报跨渠道/跨账户疑似重复
        if len(channels) >= 2 and len(accounts) >= 2:
            suspects.append({
                'date': d, 'amount': a, 'count': len(group),
                'flows': [{
                    'flow_id': f['flow_id'], 'channel': f['channel'], 'account_id': f['account_id'],
                    'merchant': f.get('merchant_norm') or f.get('counterparty', ''),
                    'classification': f.get('classification', ''),
                } for f in group],
            })
    return suspects[:50]


def run(state: dict, config: dict, *, with_chat: bool = False, min_amount: Decimal = Decimal('50')) -> dict:
    """运行四源交叉核查，返回结构化漏报/待核/重复怀疑清单。"""
    if '_pipeline_crosscheck' in state:
        return state['_pipeline_crosscheck']
    from .insights import snapshot_flows
    flows = snapshot_flows(state['flows'], state['as_of']) if state.get('as_of') else state['flows']
    links = state['links']
    view = state['view']
    school_rows = state['school_rows']
    settlements = state['settlements']
    claims = state['claims']
    linked = {l['flow_id'] for l in links}
    net_map = _net_amounts(flows)

    candidates = []
    for f in flows:
        if f.get('direction') != '支出' or f.get('dup_of') or f['flow_id'] in linked:
            continue
        net_amt = net_map.get(f['flow_id'], Decimal('0'))
        if net_amt <= 0:
            continue
        cls = f.get('classification', '')
        cat = f.get('spend_category', '')
        if cls in {'报销候选', '待判定', '待确认'}:
            candidates.append(f)
        elif cls == '个人' and cat in HIGH_SIGNAL_CATEGORIES and net_amt >= min_amount:
            candidates.append(f)

    candidates.sort(key=lambda r: (
        0 if r.get('classification') == '报销候选' else (1 if r.get('occurred_at', '').startswith('2026') else 2),
        -(net_map.get(r['flow_id'], Decimal('0'))),
        r['occurred_at'],
    ))
    chat_info = _query_chat_archive(config, candidates[:50]) if with_chat else {'status': 'skipped', 'results': {}}

    indexes = [(HintIndex(view[source + 's'], date_key, '_amount'), source, label, key, date_key)
               for source, label, key, date_key in [('payment', '台账', 'payment_id', 'date'),
                                                     ('ai_expense', 'AI费用', 'expense_id', 'pay_date'),
                                                     ('draft_expense', '待报费用', 'expense_id', 'date')]]
    schools = HintIndex(school_rows, 'req_date', 'total_amount')
    payments = HintIndex((s for s in settlements if not s.get('serial_no')), 'received_at', 'received_amount')
    findings = []
    for f in candidates:
        fid = f['flow_id']
        net_amt = net_map[fid]
        when = parse_time(f['occurred_at'][:19])
        date = when.date() if when else None
        local_h = _local_hints(f, net_amt, date, indexes)
        school_h = _school_hints(net_amt, date, schools)
        settle_h = _settlement_hints(net_amt, date, payments)
        chat_h = (chat_info.get('results') or {}).get(fid) if with_chat else None
        if with_chat and chat_h is None:
            fallback_st = 'not_queried' if chat_info.get('status') == 'ok' else chat_info.get('status', 'skipped')
            chat_h = {'status': fallback_st, 'hit_count': 0, 'hits': []}
        chat_reimb = bool(chat_h and any(h.get('reimb_signal') for h in chat_h.get('hits', [])))

        if local_h or school_h or settle_h:
            priority = 'P3_疑似已报待核对'
            next_step = (f'核对是否对应 {local_h[0]["id"]} 后执行 link-add' if local_h else
                         f'核对学校单据 {school_h[0]["serial_no"]}' if school_h else
                         '核对银行未对单报销入账后补归并')
        elif f.get('classification') == '报销候选' or (f.get('spend_category') == '科研与AI' and net_amt >= Decimal('100')) or chat_reimb:
            priority = 'P1_高置信漏报'
            next_step = f'确认经费归属后补登记台账，或若属个人支出执行 mark {fid} --as 个人 --why "..." --apply'
        else:
            priority = 'P2_待确认归属'
            next_step = f'确认是否需报销；个人支出执行 mark {fid} --as 个人 --why "..." --apply'

        findings.append({
            'finding_id': stable_id('FND', fid),
            'priority': priority,
            'flow_id': fid,
            'date': day(f['occurred_at']),
            'channel': f['channel'],
            'account_id': f['account_id'],
            'merchant': f.get('merchant_norm') or extract_effective_merchant(f) or f.get('counterparty', ''),
            'description': (f.get('description') or '')[:60],
            'gross_amount': fmt_money(money(f.get('amount'))),
            'net_amount': fmt_money(net_amt),
            'classification': f.get('classification', ''),
            'spend_category': f.get('spend_category', ''),
            'spend_subcategory': f.get('spend_subcategory', ''),
            'local_hints': local_h,
            'school_hints': school_h,
            'settlement_hints': settle_h,
            'chat_evidence': chat_h if with_chat else {'status': 'skipped'},
            'next_step': next_step,
        })

    prio_rank = {'P1_高置信漏报': 0, 'P2_待确认归属': 1, 'P3_疑似已报待核对': 2}
    findings.sort(key=lambda x: (prio_rank.get(x['priority'], 9), -(money(x['net_amount']) or Decimal('0')), x['date']))

    unmatched_inflows = [
        {
            'settlement_id': s['settlement_id'], 'flow_id': s['flow_id'],
            'received_at': day(s['received_at']), 'amount': s['received_amount'],
            'source': s.get('source', ''), 'note': s.get('note', ''),
        }
        for s in settlements if not s.get('serial_no') and s.get('received_amount')
    ]
    claim_diffs = [
        {
            'serial_no': c['学校单号'], 'summary': c['摘要'], 'claim_amount': c['申报额'],
            'detail_amount': c['本地明细金额'], 'diff': c['明细差额'], 'state': c['派生状态'],
        }
        for c in claims if c.get('明细差额')
    ]
    dup_suspects = _detect_duplicate_suspects(flows)

    by_prio = defaultdict(lambda: [0, Decimal('0')])
    for fd in findings:
        by_prio[fd['priority']][0] += 1
        by_prio[fd['priority']][1] += money(fd['net_amount']) or Decimal('0')

    return {
        'generated_at': now(),
        'chat_archive': {
            'status': chat_info.get('status', 'skipped'),
            'archive_window': chat_info.get('archive_window', ['', '']),
            'total_events': chat_info.get('total_events', 0),
            'reason': chat_info.get('reason', ''),
        },
        'summary': {
            'total_findings': len(findings),
            'by_priority': {k: {'count': v[0], 'net_amount': fmt_money(v[1])} for k, v in sorted(by_prio.items())},
            'unmatched_school_inflows': len(unmatched_inflows),
            'claim_diffs': len(claim_diffs),
            'duplicate_suspects': len(dup_suspects),
        },
        'findings': findings,
        'unmatched_school_inflows': unmatched_inflows,
        'claim_diffs': claim_diffs,
        'duplicate_suspects': dup_suspects,
    }
