# 账单与平台订单解析配置

每个JSON描述一种资金账单或平台订单的格式，不用改代码：
- 资金表格账单（CSV/XLSX）：默认`format: "table"`，由`tools/flow_ledger/parsers/table.py`解析；
- 银行PDF明细表：`format: "pdf_table"`，由`parsers/pdf_table.py`按`pdftotext -tsv`词坐标定列（表头可跨行、单元格折行并到上一条、`stop_markers`截止）；
- 平台订单与商品行项（CSV/XLSX/JSON）：`format: "order_table"`，由`parsers/orders.py`解析并按整数分最大余数法把配送费、包装费、满减优惠分摊到每个商品行项，保证`sum(item.net_amount) == order.payable_amount`。

## 验证成熟度标记

- **已实测（`real_verified`）**：`wechat_bill.json`、`alipay_bill.json`、`cmb_statement_pdf.json`、`psbc_history_pdf.json`、`ccb_debit_pdf.json`（均经真实原件实测及来源登记笔数核对）。
- **合成夹具就绪（`synthetic_ready`）**：`jd_finance_bill.json`、`cmb_credit_eml.json`、`icbc_pdf.json`、`boc_pdf.json`、`order_meituan.json`、`order_eleme.json`、`order_jd.json`、`order_taobao.json`、`order_pdd.json`、`order_xianyu.json`、`order_didi.json`、`order_12306.json`共12份（已按声明式字段映射建好并通过合成测试，拿到真实导出原件后按表头校准即可升级为实测配置，切勿误标为已实测）。

## 新增与覆盖

- 仓库里放通用格式；只在本机用或含个人信息的格式放流水处`parsers/`，同名时覆盖仓库配置（各次`parsers.load()`彼此隔离，不跨目录串台）。
- 资金账单用`python3 tools/flow_ledger parse <文件> --parser <名称>`预览后再`import`；平台订单用`order-import <文件> [--parser <名称>]`预览后再加`--apply`落盘。

```json
{
  "schema": "flow-parser-profile.v1",
  "name": "某银行_借记卡明细",
  "version": "1",
  "channel": "银行直付",
  "kind": "账单导出",
  "formats": ["csv"],
  "encodings": ["gb18030", "utf-8-sig"],
  "detect": {"any_line_contains": ["该银行导出文件开头一定会出现的字样"]},
  "header": {"required": ["occurred_at", "debit", "credit"]},
  "columns": {
    "occurred_at": ["交易日期"],
    "description": ["摘要"],
    "counterparty": ["对方户名"],
    "counterparty_account": ["对方账号"],
    "debit": ["支出金额"],
    "credit": ["存入金额"],
    "balance_after": ["余额"],
    "bank_ref": ["流水号"]
  },
  "kind_rules": [{"field": "description", "contains": "还款", "kind": "还款"}],
  "time_basis": "入账日"
}
```

银行明细没有付款方式列：导入时用`--account`指定这份明细属于哪个账户。对方账号只保留末四位。
