"""本地派生SQLite索引：每次refresh原子重建到`记账/.local/ledger.db`，只做加速查询与分析视图，不作为业务正本。

安全边界：
  - 不开放任意SQL入口；对外仅提供固定只读白名单视图（`ALLOWED_VIEWS`）与参数化筛选。
  - 所有金额同时保存原文与整数分（`*_cents`），SQLite聚合全部用整数分计算，避免浮点精度漂移。
  - 在临时库完成写入和`PRAGMA integrity_check`后再`os.replace`覆盖正式索引，断电或异常不留残库。
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
import sqlite3
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from . import coverage, store
from .insights import _date, aging_active
from .chain import CLAIM_COLUMNS, ITEM_COLUMNS, RECEIVABLE_COLUMNS
from .schema import TABLES, fields, path as table_path
from .store import FlowError, local_cache_dir, money, now, snapshot_path

DB_SCHEMA_VERSION = 'ledger-db.v3'
ALLOWED_VIEWS = (
    'v_personal_spend',
    'v_monthly_spend',
    'v_cash_advance',
    'v_claim_payee_balance',
    'v_member_due',
    'v_source_gaps',
    'v_exceptions',
    'v_yearly_spend', 'v_category_trend', 'v_merchant_stats', 'v_cashflow_monthly', 'v_reimb_aging',
)

QUERYABLE = (*ALLOWED_VIEWS, 'settlement_allocations', 'school_inflows')


def db_path(home: Path) -> Path:
    return snapshot_path(home / '.local' / 'ledger.db')


def _cents(value) -> int | None:
    m = money(value)
    if m is None:
        return None
    return int((m * Decimal('100')).to_integral_value())


def _flow_columns(row):
    day = _date(row.get('occurred_at'))
    return dict(amount_cents=_cents(row.get('amount')) or 0,
                month=day.isoformat()[:7] if day else '未知', flow_day=day.isoformat() if day else None)


def _create_table_from_cols(con: sqlite3.Connection, table: str, cols: list[str],
                            extra_cols: list[tuple[str, str]] = ()) -> None:
    col_defs = [f'"{c}" TEXT NOT NULL DEFAULT ""' for c in cols]
    for name, typ in extra_cols:
        col_defs.append(f'"{name}" {typ}')
    con.execute(f'CREATE TABLE "{table}" ({", ".join(col_defs)})')


def _insert_rows(con: sqlite3.Connection, table: str, cols: list[str], rows: list[dict],
                 extra_fn=None) -> None:
    if not rows:
        return
    extra_cols = list(extra_fn(rows[0]).keys()) if extra_fn else []
    all_cols = list(cols) + extra_cols
    placeholders = ', '.join('?' for _ in all_cols)
    quoted = ', '.join(f'"{c}"' for c in all_cols)
    sql = f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})'
    payload = []
    for r in rows:
        base = [str(r.get(c, '') or '') for c in cols]
        if extra_fn:
            ex = extra_fn(r)
            base.extend(ex[k] for k in extra_cols)
        payload.append(base)
    con.executemany(sql, payload)


def _create_views(con: sqlite3.Connection) -> None:
    con.execute("""
        CREATE VIEW snapshot_flows AS
        SELECT *, CASE WHEN currency IN ('','人民币') THEN 'CNY' ELSE upper(currency) END AS unit
        FROM flow_records WHERE flow_day IS NULL
           OR flow_day <= (SELECT value FROM metadata WHERE key='as_of')
    """)
    # 1. 个人净消费明细：剔除资金扣款重复，扣减已关联退款（按整数分聚合再换算元）
    con.execute("""
        CREATE VIEW v_personal_spend AS
        WITH refund_agg AS (
            SELECT unit, refund_of AS orig_id, COALESCE(SUM(amount_cents), 0) AS refunded_cents
            FROM snapshot_flows
            WHERE refund_of != '' AND dup_of = ''
            GROUP BY unit, refund_of
        )
        SELECT
            f.unit AS currency, f.flow_id,
            f.occurred_at,
            f.month,
            f.channel,
            f.account_id,
            COALESCE(NULLIF(f.merchant_norm,''),NULLIF(f.counterparty,''),'（未知商户）') AS merchant_norm,
            f.counterparty,
            f.description,
            COALESCE(NULLIF(f.spend_category,''),'未分类') AS spend_category,
            COALESCE(NULLIF(f.spend_subcategory,''),'待识别') AS spend_subcategory,
            f.tags,
            f.category_basis,
            printf('%.2f', f.amount_cents / 100.0) AS gross_amount,
            printf('%.2f', MIN(f.amount_cents, COALESCE(r.refunded_cents, 0)) / 100.0) AS refunded_amount,
            printf('%.2f', MAX(f.amount_cents - MIN(f.amount_cents, COALESCE(r.refunded_cents, 0)), 0) / 100.0) AS net_amount,
            f.amount_cents AS gross_cents,
            MIN(f.amount_cents, COALESCE(r.refunded_cents, 0)) AS refunded_cents,
            MAX(f.amount_cents - MIN(f.amount_cents, COALESCE(r.refunded_cents, 0)), 0) AS net_cents
        FROM snapshot_flows f
        LEFT JOIN refund_agg r ON r.orig_id = f.flow_id AND r.unit = f.unit
        WHERE f.classification = '个人'
          AND f.direction = '支出'
          AND f.dup_of = ''
    """)

    # 2. 月度×类目个人净消费汇总
    con.execute("""
        CREATE VIEW v_monthly_spend AS
        SELECT
            month, currency,
            spend_category,
            COUNT(*) AS txn_count,
            printf('%.2f', SUM(gross_cents) / 100.0) AS gross_amount,
            printf('%.2f', SUM(refunded_cents) / 100.0) AS refunded_amount,
            printf('%.2f', SUM(net_cents) / 100.0) AS net_amount,
            SUM(net_cents) AS net_cents
        FROM v_personal_spend
        GROUP BY month, currency, spend_category
        ORDER BY month DESC, net_cents DESC
    """)

    # 3. 活跃未结清垫付明细
    con.execute("""
        CREATE VIEW v_cash_advance AS
        SELECT
            "编号" AS item_id,
            "存放处" AS home,
            "经费归属" AS fund,
            "说明" AS description,
            "付款人" AS payer,
            "收款人" AS payee,
            "付款日期" AS pay_date,
            "学校单号" AS serial_no,
            "金额" AS amount,
            "已到账" AS received,
            "派生状态" AS state,
            "要处理" AS todo,
            amount_cents,
            received_cents, deduction_cents, aging_active,
            MAX(COALESCE(amount_cents, 0) - COALESCE(received_cents, 0) - deduction_cents, 0) AS unpaid_cents
        FROM expense_items
        WHERE aging_active
        ORDER BY "付款日期" DESC
    """)

    # 4. 报销单状态与差额监控
    con.execute("""
        CREATE VIEW v_claim_payee_balance AS
        SELECT
            "学校单号" AS serial_no,
            "本地案件" AS case_ids,
            "摘要" AS summary,
            "申请人" AS applicant,
            "经费卡" AS fund_code,
            "申报额" AS claim_amount,
            "收款分配" AS payees,
            "派生状态" AS state,
            "学校付款日" AS voucher_date,
            "到账情况" AS received_desc,
            "本地明细金额" AS detail_amount,
            "明细差额" AS detail_diff,
            "要处理" AS todo
        FROM claim_summary
        WHERE "派生状态" NOT IN ('已核减结清', '已到账', '已撤销', '已报销（本地记录）')
           OR "明细差额" != ''
           OR "要处理" != ''
        ORDER BY "申请日期" DESC
    """)

    # 5. 成员应收与往来余额
    con.execute("""
        CREATE VIEW v_member_due AS
        SELECT
            "人员" AS person,
            "已申报或已交出应收" AS filed_amount,
            "已到账" AS received_amount,
            "未到账余额" AS unpaid_amount,
            "待建单或待开票" AS pending_file_amount,
            "涉单笔数" AS item_count,
            "涉本人垫付代收差额" AS advance_diff,
            "成员结清净转入" AS member_transfer_net,
            "备注" AS note
        FROM receivables
    """)

    # 6. 账单渠道与月度覆盖缺口
    con.execute("""
        CREATE VIEW v_source_gaps AS
        SELECT * FROM account_coverage ORDER BY account_id
    """)

    # 7. 待处理异常总览（漏报候选 + 单据差额 + 待办费用）
    con.execute("""
        CREATE VIEW v_exceptions AS
        SELECT
            '未登记流水' AS kind,
            f.flow_id AS ref_id,
            substr(f.occurred_at, 1, 10) AS event_date,
            f.amount AS amount,
            f.classification AS status,
            COALESCE(NULLIF(f.merchant_norm, ''), f.counterparty) AS title,
            f.description AS detail
        FROM flow_records f
        LEFT JOIN flow_links l ON l.flow_id = f.flow_id
        WHERE f.classification IN ('报销候选', '待判定', '待确认')
          AND f.direction = '支出'
          AND f.dup_of = ''
          AND l.flow_id IS NULL
        UNION ALL
        SELECT
            '报销单异常' AS kind,
            "学校单号" AS ref_id,
            "申请日期" AS event_date,
            "申报额" AS amount,
            "派生状态" AS status,
            "摘要" AS title,
            CASE WHEN "明细差额" != '' THEN '明细差额=' || "明细差额" || ' ' || "要处理" ELSE "要处理" END AS detail
        FROM claim_summary
        WHERE "要处理" != '' OR "明细差额" != ''
        ORDER BY event_date DESC
    """)


def rebuild(home: Path, state: dict, *, analysis=None) -> dict:
    """从refresh内存状态原子重建本地派生SQLite数据库。"""
    local_cache_dir(home)
    target = db_path(home)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix='.ledger.', suffix='.tmp')
    os.close(fd)
    tmp = Path(name)
    con = sqlite3.connect(str(tmp))
    try:
        con.execute('PRAGMA journal_mode=OFF')
        con.execute('PRAGMA synchronous=OFF')
        con.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        con.executemany('INSERT INTO metadata (key, value) VALUES (?, ?)', [
            ('schema_version', DB_SCHEMA_VERSION),
            ('built_at', now()),
            ('as_of', state.get('as_of') or now()[:10]),
            ('generation_id', state.get('generation_id', '')),
            ('fingerprint', compute_fingerprint(home)),
        ])

        # 业务原表
        table_sources = {
            'accounts': state.get('accounts', []),
            'flow_sources': state.get('sources', []),
            'flow_records': state.get('flows', []),
            'flow_links': state.get('links', []),
            'orders': state.get('orders', []),
            'order_items': state.get('order_items', []),
            'order_links': state.get('order_links', []),
            'decisions': state.get('decisions', []),
            'settlements': state.get('settlements', []),
            'settlement_allocations': state.get('settlement_allocations', []),
            'school_inflows': state.get('school_inflows', []),
            'fetch_cycles': state.get('fetch_cycles', []),
            'school_claims': state.get('school_rows', []),
        }
        extra_schemas = {
            'flow_records': [('amount_cents', 'INTEGER'), ('month', 'TEXT NOT NULL DEFAULT ""'), ('flow_day', 'TEXT')],
            'orders': [('payable_cents', 'INTEGER')],
            'order_items': [('net_cents', 'INTEGER')],
            'settlements': [('expected_cents', 'INTEGER'), ('received_cents', 'INTEGER')],
        }
        extra_fns = {
            'flow_records': _flow_columns,
            'orders': lambda r: {'payable_cents': _cents(r.get('payable_amount')) or 0},
            'order_items': lambda r: {'net_cents': _cents(r.get('net_amount')) or 0},
            'settlements': lambda r: {'expected_cents': _cents(r.get('expected_amount')), 'received_cents': _cents(r.get('received_amount'))},
        }
        for name in TABLES:
            cols = fields(name)
            _create_table_from_cols(con, name, cols, extra_schemas.get(name, ()))
            _insert_rows(con, name, cols, table_sources.get(name, []), extra_fns.get(name))

        report = coverage.compute_coverage(state.get('accounts', []), state.get('sources', []),
                                           state.get('flows', []), as_of=state.get('as_of'))
        con.execute("""CREATE TABLE account_coverage(account_id TEXT PRIMARY KEY, channel TEXT,
            earliest_month TEXT, latest_month TEXT, covered_months INTEGER, observed_months INTEGER,
            flow_count INTEGER, covered_month_list TEXT, observed_month_list TEXT)""")
        for aid, entry in report['accounts'].items():
            channel, count = con.execute("""SELECT group_concat(DISTINCT channel),count(*) FROM flow_records
                WHERE account_id=? AND (flow_day IS NULL OR flow_day<=?)""", (aid, report['as_of'])).fetchone()
            con.execute('INSERT INTO account_coverage VALUES (?,?,?,?,?,?,?,?,?)', (
                aid, channel or '', entry['first_covered'], entry['last_covered'], len(entry['covered_months']),
                len(entry['observed_months']), count, json.dumps(entry['covered_months']), json.dumps(entry['observed_months'])))

        con.execute('CREATE TABLE trace_payments(payload TEXT NOT NULL)')
        con.executemany('INSERT INTO trace_payments VALUES (?)', (
            (json.dumps(row, ensure_ascii=False, default=str),) for row in state.get('view', {}).get('payments', [])
        ))
        # 派生视图底表
        _create_table_from_cols(con, 'claim_summary', CLAIM_COLUMNS, [('claim_cents', 'INTEGER'), ('_keys','TEXT')])
        _insert_rows(con, 'claim_summary', CLAIM_COLUMNS, state.get('claims', []),
                     lambda r: {'claim_cents': _cents(r.get('申报额')), '_keys':json.dumps(sorted(r.get('_keys',())))})

        _create_table_from_cols(con, 'expense_items', ITEM_COLUMNS,
                                [('amount_cents', 'INTEGER'), ('received_cents', 'INTEGER'), ('deduction_cents','INTEGER'), ('aging_active','INTEGER'), ('currency','TEXT'), ('_keys','TEXT'), ('_serials','TEXT')])
        _insert_rows(con, 'expense_items', ITEM_COLUMNS, state.get('items', []),
                     lambda r: {'amount_cents': _cents(r.get('金额')), 'received_cents': _cents(r.get('已到账')), 'deduction_cents': _cents(r.get('核减金额') or r.get('_deduction')) or 0,
                                'currency': r.get('currency') or 'CNY',
                                'aging_active': int(aging_active(r, date.fromisoformat(state.get('as_of') or now()[:10]))), '_keys':json.dumps(sorted(r.get('_keys',()))),
                                '_serials':json.dumps(r.get('_serials',[]))})

        _create_table_from_cols(con, 'receivables', RECEIVABLE_COLUMNS)
        _insert_rows(con, 'receivables', RECEIVABLE_COLUMNS, state.get('receivables', []))

        # 常用查询索引
        con.execute('CREATE INDEX idx_flows_cls_month ON flow_records(classification, direction, month)')
        con.execute('CREATE INDEX idx_flows_cat_month ON flow_records(spend_category, month)')
        con.execute('CREATE INDEX idx_flows_refund ON flow_records(refund_of)')
        con.execute('CREATE INDEX idx_flows_account ON flow_records(account_id, month)')
        con.execute('CREATE INDEX idx_links_flow ON flow_links(flow_id)')
        con.execute('CREATE INDEX idx_order_links_flow ON order_links(flow_id)')
        con.execute('CREATE INDEX idx_order_links_order ON order_links(order_id)')

        con.execute('CREATE INDEX idx_search ON flow_records(dup_of, occurred_at, direction, amount_cents)')
        con.execute('CREATE INDEX idx_flows_id ON flow_records(flow_id)')
        _create_views(con)
        if analysis:
            cached = {k: analysis[k] for k in ('years', 'slices', 'reimbursement')}
            con.execute("INSERT INTO metadata VALUES ('analysis',?)", (json.dumps(cached,ensure_ascii=False),))
        _build_search(con)
        con.executescript(EXTRA_VIEWS)
        con.commit()
        check_res = con.execute('PRAGMA integrity_check').fetchone()
        if not check_res or check_res[0] != 'ok':
            raise FlowError(f'SQLite索引完整性校验失败：{check_res}')
    except Exception:
        con.close()
        if tmp.exists():
            tmp.unlink()
        raise
    con.close()
    os.replace(tmp, target)
    return {'path': str(target), 'schema_version': DB_SCHEMA_VERSION, 'views': list(ALLOWED_VIEWS)}


def query_view(home: Path, view_name: str, *, month: str = '', category: str = '', person: str = '',
               limit: int = 200) -> dict:
    """只读查询白名单视图，不支持任意SQL。"""
    if view_name not in QUERYABLE:
        raise FlowError(f'未知视图“{view_name}”；可用视图：{"、".join(QUERYABLE)}')
    path = db_path(home)
    if not path.is_file():
        raise FlowError(f'SQLite索引还没生成（{path}）；先运行 refresh')
    limit = -1 if limit is None else max(1, min(int(limit or 200), 5000))
    con = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{view_name}")').fetchall()]
        clauses, params = [], []
        if month and 'month' in cols:
            clauses.append('month LIKE ?')
            params.append(f'{month}%')
        elif month and 'event_date' in cols:
            clauses.append('event_date LIKE ?')
            params.append(f'{month}%')
        if category and 'spend_category' in cols:
            clauses.append('spend_category = ?')
            params.append(category)
        if person:
            for col in ('person', 'payer', 'payee', 'applicant', 'payees'):
                if col in cols:
                    clauses.append(f'"{col}" LIKE ?')
                    params.append(f'%{person}%')
                    break
        where = f' WHERE {" AND ".join(clauses)}' if clauses else ''
        params.append(limit)
        rows = [dict(r) for r in con.execute(f'SELECT * FROM "{view_name}"{where} LIMIT ?', params).fetchall()]
    finally:
        con.close()
    return {
        'view': view_name, 'filters': {'month': month, 'category': category, 'person': person, 'limit': limit},
        'count': len(rows), 'rows': rows, 'available_views': list(QUERYABLE),
    }


SEARCH_FIELDS = (
    'merchant_norm',
    'counterparty',
    'description',
    'note',
    'spend_category',
    'spend_subcategory',
    'tags',
)


def compute_fingerprint(home):
    stats = []
    for path in [
        *(table_path(home, t) for t in TABLES),
        *(home / f for f in ('config.json', 'rules.local.json', 'taxonomy.local.json')),
    ]:
        try:
            st = snapshot_path(path).stat()
            stats.append((path.name, True, st.st_mtime_ns, st.st_size))
        except FileNotFoundError:
            stats.append((path.name, False, 0, 0))
    return hashlib.sha256(json.dumps(stats).encode()).hexdigest()


def reader(home):
    if not db_path(home).is_file():
        raise FlowError('本地索引尚未生成，请先refresh')
    con = sqlite3.connect(db_path(home).resolve().as_uri() + '?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    return closing(con)


def _matches_metadata(home, manifest, day):
    try:
        with reader(home) as con:
            meta = dict(con.execute("SELECT key,value FROM metadata WHERE key IN "
                                    "('schema_version','fingerprint','as_of','generation_id')"))
        return (bool(manifest.get('generation_id')) and meta.get('generation_id') == manifest['generation_id']
                and meta.get('as_of') == manifest.get('as_of') == day
                and meta.get('schema_version') == DB_SCHEMA_VERSION
                and meta.get('fingerprint') == compute_fingerprint(home))
    except (FlowError, OSError, sqlite3.DatabaseError):
        return False


def is_fresh(home, as_of=None):
    with store.read_snapshot(home):
        manifest = store.generation(home)
        if not _matches_metadata(home, manifest, as_of or now()[:10]):
            return False
        if store._pending(home):
            return True
        records = manifest.get('outputs')
        record = records.get('ledger_db') if isinstance(records, dict) else None
        return isinstance(record, dict) and store.sha256_file(db_path(home)) == record.get('sha256')


def _build_search(con):
    cols = ', '.join(SEARCH_FIELDS)
    for tokenizer in ('trigram', 'unicode61'):
        try:
            con.execute(
                f"CREATE VIRTUAL TABLE flows_fts USING fts5({cols}, content='flow_records', tokenize='{tokenizer}')"
            )
            break
        except sqlite3.OperationalError as exc:
            if tokenizer != 'trigram' or 'tokenizer' not in str(exc):
                raise
    con.execute("INSERT INTO flows_fts(flows_fts) VALUES ('rebuild')")
    con.execute("INSERT INTO metadata VALUES ('tokenizer', ?)", (tokenizer,))


EXTRA_VIEWS = """
CREATE VIEW v_yearly_spend AS
 SELECT currency, substr(month,1,4) year, count(*) txn_count, sum(gross_cents) gross_cents,
 sum(refunded_cents) refunded_cents, sum(net_cents) net_cents, round(avg(net_cents)) avg_cents
 FROM v_personal_spend GROUP BY currency,year ORDER BY year DESC;
CREATE VIEW v_category_trend AS
 SELECT month, currency, spend_category, txn_count, net_cents,
 coalesce(round(100.0*net_cents/nullif(sum(net_cents) OVER(PARTITION BY month,currency),0),2),0) share_pct
 FROM v_monthly_spend;
CREATE VIEW v_merchant_stats AS
 WITH cats AS (SELECT currency, merchant_norm, spend_category, count(*) n, sum(net_cents) net,
 min(substr(occurred_at,1,10)) first_day, max(substr(occurred_at,1,10)) last_day
 FROM v_personal_spend GROUP BY currency,merchant_norm, spend_category),
 ranked AS (SELECT *, row_number() OVER(PARTITION BY currency,merchant_norm ORDER BY n DESC,net DESC,spend_category) rank FROM cats)
 SELECT currency, merchant_norm, sum(n) txn_count, sum(net) net_cents, round(1.0*sum(net)/sum(n)) avg_cents,
 min(first_day) first_day, max(last_day) last_day, max(CASE WHEN rank=1 THEN spend_category END) spend_category
 FROM ranked GROUP BY currency,merchant_norm ORDER BY net_cents DESC,merchant_norm;
CREATE VIEW v_cashflow_monthly AS
 WITH cash_rows AS (
 SELECT f.unit, f.month,
 CASE WHEN o.flow_id IS NULL THEN f.direction ELSE '支出' END direction,
 coalesce(o.classification,f.classification) classification,
 CASE WHEN o.flow_id IS NULL THEN f.amount_cents ELSE -f.amount_cents END amount_cents
 FROM snapshot_flows f LEFT JOIN snapshot_flows o ON f.refund_of!='' AND f.refund_of=o.flow_id
 AND o.unit=f.unit AND o.dup_of='' AND o.direction='支出' WHERE f.dup_of=''
 ), gross AS (SELECT unit AS currency,month,
 sum(CASE WHEN direction='支出' AND classification='个人' THEN amount_cents ELSE 0 END) personal_net_cents,
 sum(CASE WHEN direction='收入' AND classification='报销到账' THEN amount_cents ELSE 0 END) reimbursement_cents,
 sum(CASE WHEN direction='收入' AND classification='奖助学金' THEN amount_cents ELSE 0 END) scholarship_cents,
 sum(CASE WHEN direction='收入' AND classification='劳务稿酬' THEN amount_cents ELSE 0 END) labor_cents,
 sum(CASE WHEN direction='收入' AND classification='收入' THEN amount_cents ELSE 0 END) other_income_cents,
 sum(CASE WHEN classification='投资理财' THEN CASE direction WHEN '支出' THEN amount_cents WHEN '收入' THEN -amount_cents ELSE 0 END ELSE 0 END) investment_net_out_cents,
 sum(CASE WHEN direction='支出' AND classification='已登记报销' THEN amount_cents ELSE 0 END) registered_cents,
 sum(CASE WHEN direction='支出' AND classification IN ('待判定','待确认','报销候选') THEN amount_cents ELSE 0 END) pending_cents
 FROM cash_rows GROUP BY unit,month)
 SELECT gross.*,
 reimbursement_cents+scholarship_cents+labor_cents+other_income_cents-investment_net_out_cents-registered_cents-pending_cents-personal_net_cents net_cents
 FROM gross ORDER BY month;
CREATE VIEW v_reimb_aging AS
 WITH active AS (SELECT *, cast(julianday((SELECT value FROM metadata WHERE key='as_of'))-julianday(substr(pay_date,1,10)) AS INTEGER) age_days
 FROM v_cash_advance)
 SELECT *, CASE WHEN age_days IS NULL THEN '日期缺失' WHEN age_days<=30 THEN '0-30天' WHEN age_days<=60 THEN '31-60天'
 WHEN age_days<=90 THEN '61-90天' ELSE '90天以上' END age_band FROM active;
"""


def search_flows(
    home,
    *,
    q='',
    date_from='',
    date_to='',
    min_amount=None,
    max_amount=None,
    category='',
    classification='',
    account='',
    channel='',
    merchant='',
    include_dup=False,
    limit=100,
):
    for val in (date_from, date_to):
        if val:
            try:
                if date.fromisoformat(val).isoformat() != val:
                    raise ValueError
            except ValueError as exc:
                raise FlowError('日期格式应为YYYY-MM-DD') from exc
    if date_from and date_to and date_from > date_to:
        raise FlowError('开始日期晚于结束日期')
    if '\x00' in q:
        raise FlowError('关键词含无效字符')
    clauses, params = [], []
    if not include_dup:
        clauses.append("dup_of=''")
    for col, val in [
        ('spend_category', category),
        ('classification', classification),
        ('account_id', account),
        ('channel', channel),
        ('merchant_norm', merchant),
    ]:
        if val:
            clauses.append(col + '=?')
            params.append(val)
    for col, val in [('occurred_at >= ?', date_from), ('occurred_at < ?', date_to + '\uffff' if date_to else '')]:
        if val:
            clauses.append(col)
            params.append(val)
    for op, val in [('>=', min_amount), ('<=', max_amount)]:
        if val is not None:
            amount = money(val)
            if amount is None or amount * 100 != (amount * 100).to_integral_value():
                raise FlowError('金额格式错误')
            clauses.append('amount_cents ' + op + ' ?')
            params.append(int(amount * 100))
    with reader(home) as con:
        con.execute('BEGIN')
        schema = con.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if not schema or schema[0] != DB_SCHEMA_VERSION:
            raise FlowError('搜索需要当前版本索引，请先refresh')
        if q:
            tokenizer = con.execute("SELECT value FROM metadata WHERE key='tokenizer'").fetchone()
            if len(q) >= 3 and tokenizer and tokenizer[0] == 'trigram' and '\x00' not in q:
                clauses.append('rowid IN (SELECT rowid FROM flows_fts WHERE flows_fts MATCH ?)')
                params.append('"' + q.replace('"', '""') + '"')
            else:
                escaped = q.replace('!', '!!').replace('%', '!%').replace('_', '!_')
                clauses.append('(' + ' OR '.join(f"{col} LIKE ? ESCAPE '!'" for col in SEARCH_FIELDS) + ')')
                params.extend(['%' + escaped + '%'] * len(SEARCH_FIELDS))
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        totals = con.execute(
            """SELECT count(*), coalesce(sum(CASE WHEN direction='支出' THEN amount_cents END),0),
                            coalesce(sum(CASE WHEN direction='收入' THEN amount_cents END),0) FROM flow_records"""
            + where,
            params,
        ).fetchone()
        rows = con.execute(
            'SELECT * FROM flow_records' + where + ' ORDER BY occurred_at DESC,rowid DESC LIMIT ?',
            [*params, max(0, min(int(limit), 5000))],
        )
        return {
            'count': totals[0],
            'rows': [dict(r) for r in rows],
            'summary': {
                'count': totals[0],
                'expense_cents': totals[1],
                'income_cents': totals[2],
                'net_cents': totals[2] - totals[1],
            },
        }


def query_monthly_cashflow(home, *, year='', connection=None):
    if connection is None:
        with reader(home) as con:
            return query_monthly_cashflow(home, year=year, connection=con)
    return [
        dict(r) for r in connection.execute('SELECT * FROM v_cashflow_monthly WHERE month LIKE ?', (year + '%',))
    ]


def query_merchant_stats(home, *, limit=25):
    return query_view(home, 'v_merchant_stats', limit=limit)['rows']


def chain_snapshot(home, *, trace_key=None):
    state = {}
    with reader(home) as con:
        con.execute('BEGIN')
        for name, table, cols in [
            ('claims', 'claim_summary', CLAIM_COLUMNS),
            ('items', 'expense_items', ITEM_COLUMNS),
        ]:
            rows = []
            for r in con.execute(f'SELECT * FROM {table}'):
                data = {k: r[k] for k in cols}
                data['_keys'] = set(json.loads(r['_keys']))
                if name == 'items':
                    data['currency'] = r['currency']
                    data['_serials'] = json.loads(r['_serials'])
                rows.append(data)
            state[name] = rows
        if trace_key is not None:
            for name, table in [
                ('flows', 'flow_records'), ('orders', 'orders'), ('links', 'flow_links'),
                ('order_links', 'order_links'), ('settlement_allocations', 'settlement_allocations'),
                ('school_inflows', 'school_inflows'), ('settlements', 'settlements'),
            ]:
                cols = ','.join(fields(table))
                state[name] = [dict(r) for r in con.execute(f'SELECT {cols} FROM {table} ORDER BY rowid')]
            state['view'] = {'payments': [json.loads(r[0]) for r in con.execute('SELECT payload FROM trace_payments')]}
    return state
