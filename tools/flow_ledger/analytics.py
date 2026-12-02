"""个人消费分析与离线看板生成器。

严格会计口径：
  - 个人净消费 = `classification == '个人' AND direction == '支出' AND dup_of == ''` 毛支出 − 已关联退款；
  - 内部转账、投资理财、还款、资金扣款重复、他人代付、成员结清、亲友往来、已登记报销全部单列，不污染个人消费；
  - 报销候选 / 待判定 / 待确认作为“待核定支出”单列，方便确认后迁入个人或报销。
输出：
  - `记账/报告/个人消费分析.md`
  - `记账/报告/个人消费分析.xlsx`
  - `记账/报告/个人财务与报销看板.html`（单文件完全离线，内置CSS/JS/SVG图表）
"""
from __future__ import annotations

import html
import json
import sys
import sqlite3
from contextlib import closing
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from .insights import compute_insights, detect_anomalies, detect_recurring, evaluate_budgets, reimbursement_aging
from .insights import _date, cutoff_date, currency_of, flow_amount, personal_net as net_amount, refund_amounts, snapshot_flows
from .reconcile_audit import run_full_audit, month_index, month_name
from .rule_learner import propose_taxonomy_rules
from .taxonomy import load_taxonomy
from .store import load_config, fmt_money, money, now, write_text

ZERO = Decimal('0')


def _build_slice(flows: list[dict], refunded_map: dict[str, Decimal], year: str = '') -> dict:
    """按年份（空字符串表示全量）计算个人消费与非消费资金流切面。"""
    personal_gross = ZERO
    personal_refund = ZERO
    personal_count = 0
    by_cat: dict[str, dict] = defaultdict(lambda: {'count': 0, 'gross': ZERO, 'refund': ZERO, 'net': ZERO})
    by_sub: dict[tuple[str, str], dict] = defaultdict(lambda: {'count': 0, 'gross': ZERO, 'refund': ZERO, 'net': ZERO})
    by_month: dict[str, dict] = defaultdict(lambda: {'count': 0, 'gross': ZERO, 'refund': ZERO, 'net': ZERO})
    by_merchant: dict[str, dict] = defaultdict(lambda: {'count': 0, 'net': ZERO, 'cats': Counter()})
    by_channel: dict[str, dict] = defaultdict(lambda: {'count': 0, 'net': ZERO})
    uncat_merchants: dict[str, dict] = defaultdict(lambda: {'count': 0, 'net': ZERO, 'sample': ''})

    # 非个人消费资金流汇总（按classification与direction）
    buckets: dict[tuple[str, str], list] = defaultdict(lambda: [0, ZERO])

    monthly_categories = defaultdict(lambda: defaultdict(Decimal))
    for f in flows:
        if f.get('dup_of'):
            if not year or (f.get('occurred_at') or '').startswith(year):
                buckets[('资金扣款重复', f.get('direction', ''))][0] += 1
                buckets[('资金扣款重复', f.get('direction', ''))][1] += money(f.get('amount')) or ZERO
            continue
        occ = f.get('occurred_at') or ''
        if year and (not _date(occ) or not occ.startswith(year)):
            continue
        cls = f.get('classification') or '未分类'
        direction = f.get('direction') or ''
        amt = flow_amount(f)
        buckets[(cls, direction)][0] += 1
        buckets[(cls, direction)][1] += amt

        if cls != '个人' or direction != '支出':
            continue
        net = net_amount(f, refunded_map)
        ref = amt - net
        personal_count += 1
        personal_gross += amt
        personal_refund += ref

        cat = f.get('spend_category') or '未分类'
        sub = f.get('spend_subcategory') or '待识别'
        ym = occ[:7] if _date(occ) else '未知'
        merch = f.get('merchant_norm') or f.get('counterparty') or '（未知商户）'
        ch = f.get('channel') or '未知'

        monthly_categories[ym][cat] += net
        for target in (by_cat[cat], by_sub[(cat, sub)], by_month[ym]):
            target['count'] += 1
            target['gross'] += amt
            target['refund'] += ref
            target['net'] += net
        by_merchant[merch]['count'] += 1
        by_merchant[merch]['net'] += net
        by_merchant[merch]['cats'][cat] += 1
        by_channel[ch]['count'] += 1
        by_channel[ch]['net'] += net
        if cat == '未分类':
            uncat_merchants[merch]['count'] += 1
            uncat_merchants[merch]['net'] += net
            if not uncat_merchants[merch]['sample']:
                uncat_merchants[merch]['sample'] = (f.get('description') or f.get('note') or '')[:30]

    personal_net = personal_gross - personal_refund
    cat_rows = []
    for cat, st in sorted(by_cat.items(), key=lambda kv: -kv[1]['net']):
        share = float((st['net'] / personal_net * 100).quantize(Decimal('0.1'))) if personal_net > 0 else 0.0
        cat_rows.append({
            'category': cat, 'count': st['count'],
            'gross': fmt_money(st['gross']), 'refund': fmt_money(st['refund']),
            'net': fmt_money(st['net']), 'net_num': float(st['net']), 'share_pct': share,
        })
    sub_rows = [
        {
            'category': cat, 'subcategory': sub, 'count': st['count'],
            'gross': fmt_money(st['gross']), 'refund': fmt_money(st['refund']), 'net': fmt_money(st['net']),
        }
        for (cat, sub), st in sorted(by_sub.items(), key=lambda kv: (-by_cat[kv[0][0]]['net'], -kv[1]['net']))
    ]
    month_rows = [
        {
            'month': m, 'count': st['count'], 'gross': fmt_money(st['gross']),
            'refund': fmt_money(st['refund']), 'net': fmt_money(st['net']), 'net_num': float(st['net']),
        }
        for m, st in sorted(by_month.items())
    ]
    top_merchants = [
        {
            'merchant': m, 'count': st['count'], 'net': fmt_money(st['net']),
            'net_num': float(st['net']),
            'category': st['cats'].most_common(1)[0][0] if st['cats'] else '未分类',
        }
        for m, st in sorted(by_merchant.items(), key=lambda kv: -kv[1]['net'])[:25]
    ]
    channel_rows = [
        {'channel': ch, 'count': st['count'], 'net': fmt_money(st['net']), 'net_num': float(st['net'])}
        for ch, st in sorted(by_channel.items(), key=lambda kv: -kv[1]['net'])
    ]
    top_uncat = [
        {'merchant': m, 'count': st['count'], 'net': fmt_money(st['net']), 'sample': st['sample']}
        for m, st in sorted(uncat_merchants.items(), key=lambda kv: -kv[1]['net'])[:20]
    ]
    categorized_count = personal_count - by_cat.get('未分类', {}).get('count', 0)
    categorized_net = personal_net - by_cat.get('未分类', {}).get('net', ZERO)
    row_cov = round(categorized_count / personal_count * 100, 1) if personal_count else None
    amt_cov = round(float(categorized_net / personal_net * 100), 1) if personal_net > 0 else None

    # 资金流非消费摘要
    def b_val(cls_name: str, direction: str) -> tuple[int, str]:
        cnt, total = buckets.get((cls_name, direction), [0, ZERO])
        return cnt, fmt_money(total)

    pending_cnt = sum(buckets.get((c, '支出'), [0, ZERO])[0] for c in ('报销候选', '待判定', '待确认'))
    pending_amt = sum((buckets.get((c, '支出'), [0, ZERO])[1] for c in ('报销候选', '待判定', '待确认')), ZERO)

    return {
        'year': year or '全部',
        'personal': {
            'count': personal_count, 'gross': fmt_money(personal_gross),
            'refund': fmt_money(personal_refund), 'net': fmt_money(personal_net),
            'row_coverage_pct': row_cov, 'amount_coverage_pct': amt_cov,
            'monthly_avg': fmt_money(personal_net / len(month_rows)) if month_rows else '0.00',
        },
        'pending_outflow': {'count': pending_cnt, 'amount': fmt_money(pending_amt)},
        'cashflow_buckets': {
            '已登记报销_支出': b_val('已登记报销', '支出'),
            '投资理财_支出': b_val('投资理财', '支出'),
            '投资理财_收入': b_val('投资理财', '收入'),
            '内部转账_合计': (
                sum(buckets.get(('内部转账', d), [0, ZERO])[0] for d in ('支出', '收入', '不计收支')),
                fmt_money(sum((buckets.get(('内部转账', d), [0, ZERO])[1] for d in ('支出', '收入', '不计收支')), ZERO)),
            ),
            '还款_合计': (
                sum(buckets.get(('还款', d), [0, ZERO])[0] for d in ('支出', '收入', '不计收支')),
                fmt_money(sum((buckets.get(('还款', d), [0, ZERO])[1] for d in ('支出', '收入', '不计收支')), ZERO)),
            ),
            '亲友往来_支出': b_val('亲友往来', '支出'),
            '亲友往来_收入': b_val('亲友往来', '收入'),
            '成员结清_支出': b_val('成员结清', '支出'),
            '成员结清_收入': b_val('成员结清', '收入'),
            '他人代付_支出': b_val('他人代付', '支出'),
            '资金扣款重复_剔除': (
                sum(buckets.get(('资金扣款重复', d), [0, ZERO])[0] for d in ('支出', '收入', '不计收支')),
                fmt_money(sum((buckets.get(('资金扣款重复', d), [0, ZERO])[1] for d in ('支出', '收入', '不计收支')), ZERO)),
            ),
            '报销到账_收入': b_val('报销到账', '收入'),
            '奖助学金_收入': b_val('奖助学金', '收入'),
            '劳务稿酬_收入': b_val('劳务稿酬', '收入'),
            '其他收入': b_val('收入', '收入'),
        },
        'categories': cat_rows,
        'subcategories': sub_rows,
        'months': month_rows,
        'monthly_categories': {m:{c:fmt_money(v) for c,v in cats.items()} for m,cats in monthly_categories.items()},
        'top_merchants': top_merchants,
        'channels': channel_rows,
        'top_uncategorized': top_uncat,
    }


def _index_status(home, generation_id):
    path = home / '.local' / 'search_index.db' if home else None
    status = dict(status='索引未刷新', generation_id='', gaps=None)
    if not path or not path.is_file():
        return status
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as con:
            meta = dict(con.execute('SELECT key,value FROM index_meta'))
            indexed = meta.get('generation_id', '')
            status.update(generation_id=indexed)
            if not indexed or not generation_id or indexed != generation_id:
                status['status'] = '索引滞后' if indexed and generation_id else '索引未刷新（代次未知）'
                return status
            broken = con.execute('SELECT count(*) FROM broken_references').fetchone()[0]
            orphan = con.execute("""SELECT count(*) FROM evidence_files WHERE referenced_in_ledger=0
                AND (extracted_invoices!='[]' OR root_scope LIKE '%/材料' OR rel_path LIKE '%材料/%')""").fetchone()[0]
            status.update(status='索引已刷新', gaps={'断开的凭证引用': broken, '未关联票据材料': orphan})
    except sqlite3.Error:
        status['status'] = '索引未刷新（元数据不可核）'
    return status


def compute(state: dict, *, year: str = '', crosscheck_data: dict | None = None,
            audit=None, as_of=None, generation_id=None) -> dict:
    home = Path(state['home']) if state.get('home') else None
    cutoff = cutoff_date(as_of or state.get('as_of') or (audit or {}).get('as_of'))
    generation_id = generation_id or state.get('generation_id') or (audit or {}).get('generation_id', '')
    all_flows = snapshot_flows(state.get('flows', []), cutoff)
    state = dict(state, as_of=cutoff, generation_id=generation_id)
    flows = [f for f in all_flows if currency_of(f) == 'CNY']
    refunded_map = refund_amounts(flows)
    years = sorted({f['occurred_at'][:4] for f in all_flows if _date(f.get('occurred_at'))})
    slices, annual = {}, {}
    for key in ['全部', *years]:
        selected = '' if key == '全部' else key
        slices[key] = _build_slice(flows, refunded_map, selected)
        annual[key] = compute_insights(state, home, selected, as_of=cutoff)
    config = state.get('config') or (load_config(home) if home else {})
    if audit is None:
        audit = run_full_audit(home, state, config, as_of=cutoff)
    if audit.get('generation_id') and generation_id and generation_id != audit['generation_id']:
        raise ValueError('快照与审计代次不同')
    if audit['as_of'] != cutoff:
        raise ValueError('快照与审计截点不同')
    rules = propose_taxonomy_rules(all_flows, load_taxonomy(home) if home else {})
    suggestions = [{k: r[k] for k in ('merchant_norm', 'spend_category', 'newly_categorized_rows',
                                       'newly_categorized_amount')} for r in rules['proposals'] if r['safe_auto_apply']][:8]

    receivables = state.get('receivables', [])
    claims = state.get('claims', [])
    claim_by_state = defaultdict(lambda: [0, ZERO])
    for c in claims:
        claim_by_state[c.get('派生状态') or '未知'][0] += 1
        claim_by_state[c.get('派生状态') or '未知'][1] += money(c.get('申报额')) or ZERO

    findings = (crosscheck_data or {}).get('findings') or []
    finding_keys = ('priority', 'date', 'merchant', 'net_amount', 'spend_category')
    annual_findings = {
        y: [{k: r.get(k, '') for k in finding_keys} for r in findings
            if y == '全部' or (r.get('date') or '').startswith(y)][:15] for y in slices
    }
    active_key = year if (year and year in slices) else '全部'
    return {
        'generated_at': cutoff, 'as_of': cutoff, 'generation_id': generation_id,
        'health_score': audit['health_score'], 'dimensions': audit['dimensions'],
        'coverage': audit['monthly_coverage'], 'closure_counts': audit['reimbursement_closure']['counts'],
        'rule_suggestions': suggestions, 'index_status': _index_status(home, generation_id),
        'insights_by_year': annual,
        'active_year': active_key,
        'years': ['全部'] + years,
        'slices': slices,
        'insights': annual[active_key],
        'reimbursement': {
            'claims_total': len(claims),
            'items_total': len(state.get('items', [])),
            'claims_by_state': [
                {'state': k, 'count': v[0], 'amount': fmt_money(v[1])}
                for k, v in sorted(claim_by_state.items(), key=lambda kv: -kv[1][1])
            ],
            'receivables': receivables,
        },
        'crosscheck_summary': (crosscheck_data or {}).get('summary', {}),
        'crosscheck_top': findings[:25], 'annual_findings': annual_findings,
    }


def _insight_tables(data):
    ins = data['insights']
    cash = ins['cashflow']
    yield (
        '月度现金流与收支净额（元）',
        ['月份', '报销到账', '奖助', '劳务', '其他收入', '个人消费', '投资净流出', '报销支出', '待核定', '净额'],
        [
            [
                r['month'],
                *[
                    fmt_money(Decimal(r[k]) / 100)
                    for k in (
                        'reimbursement_cents',
                        'scholarship_cents',
                        'labor_cents',
                        'other_income_cents',
                        'personal_net_cents',
                        'investment_net_out_cents',
                        'registered_cents',
                        'pending_cents',
                        'net_cents',
                    )
                ],
            ]
            for r in cash
        ],
    )
    yield (
        '周期性/订阅支出',
        ['商户', '类目', '周期', '均额', '最近日期', '预计年化'],
        [
            [r[k] for k in ('merchant', 'category', 'period', 'average', 'latest', 'annualized')]
            for r in ins['recurring']
        ],
    )
    yield (
        '异常消费',
        ['日期', '商户', '类目', '净额'],
        [[r[k] for k in ('date', 'merchant', 'category', 'net')] for r in ins['anomalies']['transactions']],
    )
    yield (
        '月度尖峰归因',
        ['月份', '净消费', '前三项贡献'],
        [
            [
                r['month'],
                r['net'],
                '、'.join(f'{v["merchant"]}（{v["category"]}）{v["net"]}元' for v in r['contributors']),
            ]
            for r in ins['anomalies']['months']
        ],
    )
    if ins['budgets']['configured']:
        yield (
            '预算执行状态',
            ['期间', '类目', '预算', '已用', '剩余', '使用率(%)', '状态'],
            [
                [r[k] for k in ('period', 'category', 'budget', 'spent', 'remaining', 'percent', 'status')]
                for r in ins['budgets']['rows']
            ],
        )
    else:
        yield '预算执行状态', ['配置'], [['尚未配置预算']]
    if len(ins['by_currency']) > 1:
        yield ('分币种月度现金流', ['币种', '月份', '个人支出净现金流出', '净额'],
               [[code, r['month'], fmt_money(Decimal(r['personal_net_cents']) / 100),
                 fmt_money(Decimal(r['net_cents']) / 100)] for code, detail in ins['by_currency'].items()
                for r in detail['cashflow']])
    yield '当前未结费用账龄', ['账龄', '未结费用数'], list(ins['aging']['bands'].items())
    yield (
        '报销周期健康度',
        ['阶段', '单数', '平均天数', '中位天数'],
        [[k, v['count'], v['mean_days'], v['median_days']] for k, v in ins['aging']['cycles'].items()],
    )


def _render_markdown(data: dict) -> str:
    s = data['slices'][data['active_year']]
    p = s['personal']
    b = s['cashflow_buckets']
    def pct(value):
        return '无可比分母' if value is None else f'{value}%'
    lines = [
        f'# 个人消费与财务分析（{data["active_year"]}）',
        '',
        f'生成：{data["generated_at"]}。严格剔除内部转账、投资理财、信用卡/花呗/白条还款、资金扣款重复、已登记报销、亲友与成员往来；匹配退款已冲减净额。',
        '',
        '## 核心口径总览',
        '',
        '| 指标 | 笔数 | 金额（元） | 说明 |',
        '|---|---:|---:|---|',
        f'| 个人消费毛支出 | {p["count"]} | {p["gross"]} | `classification=个人` 有效支出 |',
        f'| 匹配个人退款 | — | -{p["refund"]} | 强单号或同商户窗口匹配，不超退 |',
        f'| **个人净消费** | **{p["count"]}** | **{p["net"]}** | 月均{p["monthly_avg"]}元；类目覆盖率按笔{pct(p["row_coverage_pct"])}／按额{pct(p["amount_coverage_pct"])} |',
        f'| 待核定支出（报销候选/待判定/待确认） | {s["pending_outflow"]["count"]} | {s["pending_outflow"]["amount"]} | 单列，不混入个人消费 |',
        f'| 已登记报销支出 | {b["已登记报销_支出"][0]} | {b["已登记报销_支出"][1]} | 已关联报销台账 |',
        f'| 投资理财申购／赎回 | {b["投资理财_支出"][0]} / {b["投资理财_收入"][0]} | {b["投资理财_支出"][1]} / {b["投资理财_收入"][1]} | 基金、小金库、余额宝等资产配置 |',
        f'| 内部转账与小荷包 | {b["内部转账_合计"][0]} | {b["内部转账_合计"][1]} | 跨行互转、自动攒、钱包充提 |',
        f'| 信用卡/花呗/白条还款 | {b["还款_合计"][0]} | {b["还款_合计"][1]} | 偿还信用欠款，消费端已计 |',
        f'| 资金扣款重复剔除 | {b["资金扣款重复_剔除"][0]} | {b["资金扣款重复_剔除"][1]} | 银行卡扣款腿与钱包消费去重 |',
        f'| 报销到账／奖助学金／劳务稿酬 | {b["报销到账_收入"][0]} / {b["奖助学金_收入"][0]} / {b["劳务稿酬_收入"][0]} | {b["报销到账_收入"][1]} / {b["奖助学金_收入"][1]} / {b["劳务稿酬_收入"][1]} | 学校分项入账 |',
        '',
        '## 个人消费按一级类目',
        '',
        '| 类目 | 笔数 | 毛支出（元） | 退款（元） | 净消费（元） | 占比 |',
        '|---|---:|---:|---:|---:|---:|',
    ]
    for r in s['categories']:
        lines.append(f'| {r["category"]} | {r["count"]} | {r["gross"]} | {r["refund"]} | {r["net"]} | {r["share_pct"]:.1f}% |')

    lines += ['', '## 个人消费按细分二级类目（Top 30）', '', '| 一级类目 | 二级类目 | 笔数 | 净消费（元） |', '|---|---|---:|---:|']
    for r in s['subcategories'][:30]:
        lines.append(f'| {r["category"]} | {r["subcategory"]} | {r["count"]} | {r["net"]} |')

    lines += ['', '## 月度个人净消费趋势', '', '| 月份 | 笔数 | 毛支出（元） | 退款（元） | 净消费（元） |', '|---|---:|---:|---:|---:|']
    for r in s['months']:
        lines.append(f'| {r["month"]} | {r["count"]} | {r["gross"]} | {r["refund"]} | {r["net"]} |')

    lines += ['', '## Top 20 规范商户（按个人净消费）', '', '| 商户 | 主要类目 | 笔数 | 净消费（元） |', '|---|---|---:|---:|']
    for r in s['top_merchants'][:20]:
        lines.append(f'| {r["merchant"]} | {r["category"]} | {r["count"]} | {r["net"]} |')

    lines += ['', '## 支付渠道分布', '', '| 渠道 | 笔数 | 净消费（元） |', '|---|---:|---:|']
    for r in s['channels']:
        lines.append(f'| {r["channel"]} | {r["count"]} | {r["net"]} |')

    if s['top_uncategorized']:
        lines += ['', '## 未分类高额商户（供迭代`taxonomy.local.json`）', '', '| 商户 | 笔数 | 净消费（元） | 摘要样例 |', '|---|---:|---:|---|']
        for r in s['top_uncategorized'][:15]:
            lines.append(f'| {r["merchant"]} | {r["count"]} | {r["net"]} | {r["sample"]} |')

    if data['reimbursement']['receivables']:
        lines += ['', '## 报销应收与成员往来', '',
                  '| 人员 | 币种 | 已申报应收 | 已到账 | 审核核减 | 未到账余额 | 待建单/待开票 | 涉本人垫付代收差额 | 成员结清净转入 |',
                  '|---|---|---:|---:|---:|---:|---:|---:|---:|']
        for r in data['reimbursement']['receivables']:
            lines.append(f'| {r["人员"]} | {r.get("币种") or "CNY"} | {r["已申报或已交出应收"]} | {r["已到账"]} | {r.get("审核核减") or "0.00"} | {r["未到账余额"]} | '
                         f'{r["待建单或待开票"]} | {r["涉本人垫付代收差额"] or "—"} | {r["成员结清净转入"] or "—"} |')
    for title, headers, rows in _insight_tables(data):
        lines.extend(['', '## '+title, '', ' | '.join(headers), ' | '.join('---' for _ in headers)])
        lines.extend(' | '.join(str(v).replace('|', '｜').replace('\n', ' ') for v in row) for row in rows)
    return '\n'.join(lines) + '\n'


def table(title, headers, rows):
    head = ''.join(f'<th>{html.escape(str(h))}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{html.escape(str(v))}</td>' for v in row) + '</tr>' for row in rows)
    return f'<section class="card"><h2>{title}</h2><table><tr>{head}</tr>{body}</table></section>'


def _index_section(index):
    rows = [[index['status'], index['generation_id'] or '未知',
             '、'.join(f'{k} {v}' for k, v in (index['gaps'] or {}).items()) or '待核']]
    return table('统一索引状态与凭证缺口', ['状态', '索引代次', '凭证缺口'], rows)


def update_index_section(html_path, target, status):
    raw = html_path.read_text(encoding='utf-8')
    prefix, start, remainder = raw.partition('<!-- index:start -->')
    _, end, suffix = remainder.partition('<!-- index:end -->')
    if not start or not end:
        raise ValueError('看板缺少索引状态区，请刷新主代次')
    write_text(target, prefix + start + _index_section(status) + end + suffix)


def _render_html(data: dict) -> str:
    metrics = [[name, d['numerator'], d['denominator'], d['pct'] if d['rate'] is not None else '—', d['score'],
                d['max_score'], d['excluded_count'], d['unverifiable_count'], d['as_of']]
               for name, d in data['dimensions'].items()]
    sections = [table('五维财务健康评分卡 · ' + str(data['health_score']) + '/100',
                      ['指标', '分子', '分母', '百分率', '得分', '满分', '排除', '不可核', '截点'], metrics)]
    counts = data['closure_counts']
    sections.append(table('报销单流转', ['当前状态', '单数', '申报金额'],
                          [[r['state'], r['count'], r['amount']] for r in data['reimbursement']['claims_by_state']]))
    sections.append(table('报销全链与到账闭合', ['指标', '分子', '分母', '分母口径'],
                          [[k, v['matched'], v['total'], base] for (k, v), base in zip(counts.items(),
                           ['学校已付单', '学校已付本人单', '学校已付本人单', '学校入账流水', '报销入账流水'])]))
    rules = data['rule_suggestions']
    sections.append(table('规则学习 · 零回归建议预览', ['商户', '建议类目', '新增分类笔数', '涉及金额'],
                          [[r[k] for k in ('merchant_norm', 'spend_category', 'newly_categorized_rows',
                                           'newly_categorized_amount')] for r in rules] or [['暂无建议', '', '', '']]))
    sections.append('<!-- index:start -->' + _index_section(data['index_status']) + '<!-- index:end -->')
    accounts = data['coverage']['accounts']
    fields = [('zero_months', '零交易月'), ('all_covered_months', '完整月'), ('partial_months', '部分月'),
              ('observed_months', '观测月'), ('missing_months', '缺口月')]
    seen = {m for row in accounts.values() for key, _ in fields for m in row.get(key, [])}
    end = data['coverage']['as_of_month']
    months = [month_name(i) for i in range(month_index(min(seen | {end})), month_index(end) + 1)]
    matrix = []
    for aid, row in sorted(accounts.items()):
        missing = '—' if row['all_covered_months'] else '从未覆盖'
        matrix.append([aid if row['all_covered_months'] else aid + '（从未覆盖）', *(next((label for key, label in fields if m in row[key]), missing) for m in months)])
    heatmap = table('账户月度覆盖矩阵', ['账户', *months], matrix)
    for i, label in enumerate([v for _, v in fields] + ['从未覆盖']):
        heatmap = heatmap.replace(f'<td>{label}</td>', f'<td class="heat h{i}">{label}</td>')
    sections.append(heatmap)
    annual_tables = {year: list(_insight_tables({'insights': ins})) for year, ins in data['insights_by_year'].items()}
    data = {k: data[k] for k in ('generation_id', 'as_of', 'active_year', 'years', 'generated_at', 'slices',
                                  'annual_findings', 'reimbursement')}
    data['annual_tables'] = annual_tables
    payload = json.dumps(data, ensure_ascii=False).replace('</', '<\\/')
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>个人消费与报销管理看板</title>
<style>
:root {{
  --bg: #0f1117; --card: #171a23; --border: #262b38; --text: #e6e9f2;
  --muted: #8b93a7; --accent: #4f8cff; --green: #38c172; --amber: #f59e0b; --red: #ef4444;
  --c1:#4f8cff; --c2:#38c172; --c3:#f59e0b; --c4:#a855f7; --c5:#ec4899; --c6:#14b8a6; --c7:#fb7185; --c8:#64748b;
}}
@media (prefers-color-scheme: light) {{
  :root {{ --bg:#f5f7fb; --card:#ffffff; --border:#e2e8f0; --text:#0f172a; --muted:#64748b; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin:0; padding:24px; background:var(--bg); color:var(--text); font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }}
.wrap {{ max-width: 1200px; margin: 0 auto; }}
.head {{ display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; margin-bottom:20px; }}
.head h1 {{ margin:0; font-size:20px; }}
.meta {{ color:var(--muted); font-size:12px; }}
.controls {{ display:flex; align-items:center; gap:8px; }}
select {{ background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:6px 12px; font-size:14px; }}
.kpis {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(200px,1fr)); gap:12px; margin-bottom:20px; }}
.card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; }}
.kpi-label {{ color:var(--muted); font-size:12px; }}
.kpi-val {{ font-size:22px; font-weight:700; margin:4px 0; font-variant-numeric:tabular-nums; }}
.kpi-sub {{ color:var(--muted); font-size:12px; }}
.grid2 {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(460px,1fr)); gap:16px; margin-bottom:16px; }}
h2 {{ margin:0 0 12px; font-size:15px; }}
.bar-row {{ display:grid; grid-template-columns:110px 1fr 90px 52px; align-items:center; gap:8px; margin:7px 0; font-size:13px; }}
.bar-track {{ height:10px; background:var(--border); border-radius:5px; overflow:hidden; }}
.bar-fill {{ height:100%; border-radius:5px; }}
.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
th, td {{ padding:7px 8px; border-bottom:1px solid var(--border); text-align:left; }}
th {{ color:var(--muted); font-weight:500; }}
.card {{ overflow-x:auto; }}
.heat {{ white-space:nowrap; font-weight:600; }}
.h0,.h1 {{background:rgba(56,193,114,.14)}} .h2,.h3 {{background:rgba(245,158,11,.14)}}
.h4,.h5 {{background:rgba(239,68,68,.12)}}
.h0,.h1 {{color:var(--green)}} .h2,.h3 {{color:var(--amber)}} .h4,.h5 {{color:var(--red)}}
.tag {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; border:1px solid var(--border); }}
.p1 {{ color:var(--red); border-color:var(--red); }}
.p2 {{ color:var(--amber); border-color:var(--amber); }}
.p3 {{ color:var(--accent); border-color:var(--accent); }}
svg {{ width:100%; display:block; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div>
      <h1>个人消费与实验室报销综合看板</h1>
      <div class="meta">快照代次 {html.escape(data["generation_id"] or "未登记")} · 截至 <span id="genAt"></span> · 严格去重并分离内部转账、理财、还款与报销资金流</div>
    </div>
    <div class="controls">
      <label for="yearSel" class="meta">统计口径：</label>
      <select id="yearSel"></select>
    </div>
  </div>
  <div class="kpis" id="kpis"></div>
  <div class="grid2">
    <div class="card"><h2>一级消费类目分布（个人净消费）</h2><div id="catBars"></div></div>
    <div class="card"><h2>月度个人净消费趋势</h2><div id="monthChart"></div></div>
  </div>
  <div class="grid2">
    <div class="card"><h2>Top 15 商户（个人净消费）</h2><table id="merchTbl"></table></div>
    <div class="card"><h2>非消费资金流与收入分项</h2><table id="bucketTbl"></table></div>
  </div>
  <div class="grid2">
    <div class="card"><h2>报销应收与成员往来</h2><table id="recvTbl"></table></div>
    <div class="card"><h2>跨源核查高优先待核项</h2><table id="findTbl"></table></div>
  </div>
  <div id="insightTables"></div>
  {''.join(sections)}
</div>
<script>
const DATA = {payload};
const COLORS = ['var(--c1)','var(--c2)','var(--c3)','var(--c4)','var(--c5)','var(--c6)','var(--c7)','var(--c8)'];
document.getElementById('genAt').textContent = DATA.generated_at;
const sel = document.getElementById('yearSel');
DATA.years.forEach(y => {{
  const o = document.createElement('option');
  o.value = y; o.textContent = y === '全部' ? '全部年份' : y + '年';
  if (y === DATA.active_year) o.selected = true;
  sel.appendChild(o);
}});
function esc(s) {{ return String(s ?? '').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c])); }}
function render(year) {{
  renderFindings(year);
  const s = DATA.slices[year] || DATA.slices['全部'];
  document.getElementById('insightTables').innerHTML = DATA.annual_tables[year].map(([title,headers,rows]) =>
    '<section class="card"><h2>'+esc(title)+'</h2><table><tr>'+headers.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr>'+
    rows.map(r=>'<tr>'+r.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('')+'</table></section>').join('');
  const p = s.personal, b = s.cashflow_buckets;
  document.getElementById('kpis').innerHTML = [
    ['个人净消费', '¥' + p.net, p.count + '笔 · 月均 ¥' + p.monthly_avg],
    ['类目覆盖率', p.row_coverage_pct == null ? '—' : p.row_coverage_pct + '%', '按金额 ' + (p.amount_coverage_pct ?? '—') + '% 已识别'],
    ['待核定支出', '¥' + s.pending_outflow.amount, s.pending_outflow.count + '笔（报销候选/待判定）'],
    ['报销到账', '¥' + b['报销到账_收入'][1], b['报销到账_收入'][0] + '笔 · 奖助 ¥' + b['奖助学金_收入'][1]],
    ['剔除重复/流转', (b['资金扣款重复_剔除'][0] + b['内部转账_合计'][0] + b['还款_合计'][0]) + '笔', '扣款腿/转账/还款已隔离'],
  ].map(([l,v,sub]) => `<div class="card"><div class="kpi-label">${{esc(l)}}</div><div class="kpi-val">${{esc(v)}}</div><div class="kpi-sub">${{esc(sub)}}</div></div>`).join('');

  const maxCat = Math.max(...s.categories.map(c => c.net_num), 1);
  document.getElementById('catBars').innerHTML = s.categories.slice(0, 12).map((c, i) => `
    <div class="bar-row">
      <div>${{esc(c.category)}}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${{(c.net_num/maxCat*100).toFixed(1)}}%;background:${{COLORS[i%COLORS.length]}}"></div></div>
      <div class="num">¥${{esc(c.net)}}</div>
      <div class="num meta">${{c.share_pct.toFixed(1)}}%</div>
    </div>`).join('') || '<div class="meta">暂无数据</div>';

  const ms = s.months.slice(-18);
  const maxM = Math.max(...ms.map(m => m.net_num), 1);
  const w = 520, h = 210, pad = 28, bw = ms.length ? Math.max(10, Math.floor((w - pad*2) / ms.length) - 4) : 16;
  const bars = ms.map((m, idx) => {{
    const bh = Math.max(2, Math.round(m.net_num / maxM * (h - pad - 24)));
    const x = pad + idx * ((w - pad*2) / Math.max(ms.length, 1));
    const y = h - pad - bh;
    const lbl = m.month.slice(2);
    return `<g><title>${{esc(m.month)}}: ¥${{esc(m.net)}} (${{m.count}}笔)</title><rect x="${{x.toFixed(1)}}" y="${{y}}" width="${{bw}}" height="${{bh}}" rx="3" fill="var(--accent)"/><text x="${{(x+bw/2).toFixed(1)}}" y="${{h-10}}" text-anchor="middle" fill="var(--muted)" font-size="9">${{esc(lbl)}}</text></g>`;
  }}).join('');
  document.getElementById('monthChart').innerHTML = `<svg viewBox="0 0 ${{w}} ${{h}}" height="220">${{bars}}</svg>`;

  document.getElementById('merchTbl').innerHTML = '<tr><th>商户</th><th>类目</th><th class="num">笔数</th><th class="num">净额</th></tr>' +
    s.top_merchants.slice(0, 15).map(m => `<tr><td>${{esc(m.merchant)}}</td><td><span class="tag">${{esc(m.category)}}</span></td><td class="num">${{m.count}}</td><td class="num">¥${{esc(m.net)}}</td></tr>`).join('');

  document.getElementById('bucketTbl').innerHTML = '<tr><th>分项</th><th class="num">笔数</th><th class="num">金额（元）</th></tr>' +
    Object.entries(b).map(([k,[cnt,amt]]) => `<tr><td>${{esc(k)}}</td><td class="num">${{cnt}}</td><td class="num">¥${{esc(amt)}}</td></tr>`).join('');
}}
document.getElementById('recvTbl').innerHTML = '<tr><th>人员</th><th>币种</th><th class="num">已申报应收</th><th class="num">已到账</th><th class="num">核减</th><th class="num">未到账</th><th class="num">待建单</th></tr>' +
  (DATA.reimbursement.receivables || []).map(r => `<tr><td>${{esc(r['人员'])}}</td><td>${{esc(r['币种'] || 'CNY')}}</td><td class="num">${{esc(r['已申报或已交出应收'])}}</td><td class="num">${{esc(r['已到账'])}}</td><td class="num">${{esc(r['审核核减'] || '0.00')}}</td><td class="num">${{esc(r['未到账余额'])}}</td><td class="num">${{esc(r['待建单或待开票'])}}</td></tr>`).join('');
function renderFindings(year) {{
document.getElementById('findTbl').innerHTML = '<tr><th>优先级</th><th>日期</th><th>商户</th><th class="num">净额</th><th>类目</th></tr>' +
  (DATA.annual_findings[year] || []).map(f => {{
    const cls = f.priority.startsWith('P1') ? 'p1' : (f.priority.startsWith('P2') ? 'p2' : 'p3');
    return `<tr><td><span class="tag ${{cls}}">${{esc(f.priority)}}</span></td><td>${{esc(f.date)}}</td><td>${{esc(f.merchant)}}</td><td class="num">¥${{esc(f.net_amount)}}</td><td>${{esc(f.spend_category)}}</td></tr>`;
  }}).join('');
}}
sel.addEventListener('change', () => render(sel.value));
render(sel.value);
</script>
</body>
</html>
"""


def write_analytics(home: Path, state: dict, *, year: str = '', crosscheck_data: dict | None = None,
                    label: str = '', data=None, audit=None, as_of=None, generation_id=None) -> dict:
    """生成个人消费分析MD、XLSX与完全离线HTML看板。"""
    if data is None:
        data = compute(dict(state, home=home), year=year, crosscheck_data=crosscheck_data,
                       audit=audit, as_of=as_of, generation_id=generation_id)
    out = home / '报告' / label if label else home / '报告'
    out.mkdir(parents=True, exist_ok=True)
    md_path = out / '个人消费分析.md'
    html_path = out / '个人财务与报销看板.html'
    xlsx_path = out / '个人消费分析.xlsx'

    write_text(md_path, _render_markdown(data))
    write_text(html_path, _render_html(data))

    tools = Path(__file__).resolve().parents[1]
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    from simple_xlsx import write_xlsx
    s = data['slices'][data['active_year']]
    headers = ['一级类目', '二级类目', '笔数', '毛支出', '退款', '净消费']
    rows = [[r['category'], r['subcategory'], str(r['count']), r['gross'], r['refund'], r['net']]
            for r in s['subcategories']]
    write_xlsx(xlsx_path, '个人消费分类', headers, rows, [16, 18, 10, 14, 14, 14], numeric={2, 3, 4, 5})

    return {
        'active_year': data['active_year'],
        'personal': s['personal'],
        'pending_outflow': s['pending_outflow'],
        'top_categories': s['categories'][:8],
        'outputs': [str(md_path), str(xlsx_path), str(html_path)],
    }
