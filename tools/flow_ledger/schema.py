"""流水处各表的列。改列只在这里改；读旧表时缺的列按空值处理。"""
from __future__ import annotations

TABLES = {
    'accounts': ('accounts.csv', [
        'account_id', 'holder', 'kind', 'institution', 'tail4', 'currency', 'aliases', 'statement_sources',
        'repay_from', 'last_reconciled', 'balance_snapshot', 'active_from', 'active_to', 'evidence', 'note']),
    'flow_sources': ('flow_sources.csv', [
        'source_id', 'channel', 'parser', 'parser_version', 'holder', 'kind', 'period_start', 'period_end',
        'obtained_at', 'obtained_via', 'file', 'sha256', 'bytes', 'rows', 'skipped', 'status', 'note',
        'account_id', 'period_basis', 'source_kind', 'coverage_months']),
    'flow_records': ('flow_records.csv', [
        'flow_id', 'source_id', 'locator', 'holder', 'account_id', 'channel', 'funding_text', 'direction', 'kind',
        'occurred_at', 'time_basis', 'amount', 'currency', 'original_amount', 'original_currency',
        'counterparty', 'counterparty_tail4', 'txn_ref', 'merchant_order_ref', 'platform_order_ref', 'bank_ref',
        'description', 'note', 'status', 'balance_after', 'refund_of', 'dup_of', 'classification', 'class_basis',
        'rule_version', 'spend_category', 'spend_subcategory', 'merchant_norm', 'tags', 'category_basis',
        'taxonomy_version', 'source_refs', 'revision_status']),
    'flow_links': ('flow_links.csv', [
        'link_id', 'flow_id', 'target_home', 'target_kind', 'target_id', 'role', 'amount', 'basis', 'rule',
        'confirmed_by', 'at', 'note']),
    'orders': ('orders.csv', [
        'order_id', 'source_id', 'locator', 'platform', 'buyer', 'platform_order_ref', 'parent_order_ref',
        'merchant_norm', 'ordered_at', 'time_basis', 'status', 'currency', 'items_amount', 'fee_amount',
        'discount_amount', 'payable_amount', 'payment_channel', 'payment_ref', 'spend_category',
        'spend_subcategory', 'note']),
    'order_items': ('order_items.csv', [
        'item_id', 'order_id', 'line_no', 'sku_ref', 'title', 'quantity', 'gross_amount', 'discount_amount',
        'fee_amount', 'net_amount', 'currency', 'status', 'reimb_scope', 'spend_category', 'spend_subcategory',
        'expense_ref', 'note']),
    'order_links': ('order_links.csv', [
        'link_id', 'order_id', 'item_id', 'flow_id', 'role', 'amount', 'basis', 'rule', 'confirmed_by', 'at', 'note']),
    'decisions': ('decisions.csv', [
        'decision_id', 'subject_type', 'subject_id', 'field', 'action', 'value', 'why', 'actor', 'at']),
    'settlements': ('settlements.csv', [
        'settlement_id', 'serial_no', 'claim_ref', 'payee', 'expected_amount', 'school_status',
        'school_observed_at', 'voucher_date', 'flow_id', 'received_amount', 'received_at', 'basis', 'source',
        'note', 'deduction_amount', 'evidence_level', 'allocation_ids']),
    'settlement_allocations': ('settlement_allocations.csv', [
        'allocation_id', 'flow_id', 'serial_no', 'payee', 'allocated_amount', 'deduction_amount', 'currency',
        'evidence_basis', 'source', 'at', 'note']),
    'school_inflows': ('school_inflows.csv', [
        'inflow_id', 'flow_id', 'source_id', 'locator', 'occurred_at', 'amount', 'currency', 'account_id',
        'classification', 'voucher_year', 'voucher_month', 'voucher_series', 'voucher_seq', 'voucher_key',
        'raw_remark', 'dedup_remark', 'memo_category', 'applicant_hint', 'abstract_hint', 'parse_status',
        'confidence', 'match_state', 'matched_serials', 'note']),
    'fetch_cycles': ('fetch_cycles.csv', [
        'cycle_id', 'month', 'account_id', 'channel', 'stage', 'owner_interventions', 'intervention_reasons',
        'source_ids', 'updated_at', 'note']),
    'school_claims': ('学校单据.csv', [
        'serial_no', 'account', 'bill_type', 'req_date', 'fund_code', 'abstract', 'status_code', 'status_name',
        'finished', 'approved_at', 'voucher_no', 'voucher_date', 'voucher_amount', 'total_amount', 'payees', 'applicant',
        'case_ids', 'observed_at', 'source']),
}

CORE_TABLES = ('accounts', 'flow_sources', 'flow_records', 'flow_links', 'settlements', 'school_claims')
EXT_TABLES = ('orders', 'order_items', 'order_links', 'decisions', 'settlement_allocations', 'school_inflows', 'fetch_cycles')

DIRECTIONS = ('支出', '收入', '不计收支')
FLOW_KINDS = ('消费', '转账', '成员结清', '还款', '退款', '充值', '提现', '利息', '报销到账', '订单', '其他')
LINK_KINDS = ('payment', 'ai_expense', 'draft_expense', 'ai_recharge', 'invoice', 'flow')
ROLES = ('支付记录', '资金扣款', '订单', '退款', '还款', '成员结清', '到账')
MANUAL_CLASSES = (
    '个人', '报销候选', '待判定', '待确认', '已登记报销',
    '内部转账', '还款', '退款', '投资理财', '成员结清', '亲友往来',
    '报销到账', '奖助学金', '劳务稿酬', '收入', '他人代付', '资金扣款重复',
)


def fields(table: str) -> list[str]:
    return TABLES[table][1]


def path(home, table: str):
    return home / TABLES[table][0]
