"""整体报销记账：各渠道付款流水与现有台账、学校单据、到账的全链互通。

设计正本：docs/整体报销记账体系_20261201.md（owner裁决D0018）。
只读汇总lab、FTS、AI台账和案件。流水写入profile的flow_home，活动迁移写入显式指定的目标目录。

扩展点：
  - parsers/：表格账单按JSON配置解析（data/flow_parsers/*.json，流水处parsers/*.json），
    其他格式用`parsers.register`注册函数；
  - ledgers.LEDGER_READERS：再接一类正本台账；
  - link.LINK_RULES：归并规则按顺序执行，前一条命中即停；
  - data/flow_rules.json＋流水处rules.local.json：分类规则和学校状态映射。
"""

VERSION = '0.1.0'
