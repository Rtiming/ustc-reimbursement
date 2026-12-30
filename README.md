# USTC Reimbursement Toolkit

中文 | [English](README.en.md)

[![Version](https://img.shields.io/badge/version-0.7.0--beta.1-orange.svg)](docs/releases/v0.7.0-beta.1.md)
[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](docs/部署指南.md)

中国科大报销工作台，供经办人和AI代理共用：导入发票和付款记录，关联行程，按规则分单，继续填报，处理补件，最后导出Excel清单和A4附件。人工从桌面入口操作，代理通过MCP或CLI操作同一批活动和任务。

适合在科大经常替活动、项目或课题组跑报销的同学和老师。这是独立社区项目，不是学校官方服务；学校登录、短信验证码和最终确认仍由本人在学校页面完成。

当前是0.7.0-beta.1测试版（[中英文发布说明](docs/releases/v0.7.0-beta.1.md)），适合隔离安装、试用材料处理和接口评估；各类付款方式、真实导出和5分钟整批目标还没有全部验收，旧0.4安装不会自动获得本版的安全修复。Windows完整离线包自带Python和固定依赖，解压后双击“安装报销工作台.cmd”；Windows功能入口见[Windows适配与功能验收](docs/Windows适配与功能验收.md)。

## 下载与安装

从[Releases](https://github.com/Rtiming/ustc-reimbursement/releases)下载`ustc-reimbursement-*.zip`，解压到可写目录。请选择发行附件，GitHub自动生成的“Source code”压缩包主要供开发者使用。

| 系统 | 在解压目录执行 | 安装后自检 |
| --- | --- | --- |
| macOS | `sh install.sh`，或打开“安装与自检.command” | `sh install.sh --check` |
| Windows | 双击`install.cmd`，或在终端执行`install.cmd` | `install.cmd --check` |
| Linux | `sh install.sh` | `sh install.sh --check` |

首次联网安装本目录专属的Python和锁定依赖，默认不下载OCR模型；不需要提前安装Python，不改变全局PATH和AI客户端配置。需要扫描件识别时加`--with-ocr`。默认创建空白私人规范库，真实规则需要按单位要求配置。

安装报告在`.local/self-check-current.json`指向的HTML文件中。需要自己的资料目录和专项，例如：

```sh
sh install.sh --data-dir /绝对路径/报销资料 --profile-id project_alpha --title "项目甲" --mode student_activity
```

Windows将入口换成`install.cmd`，路径换成本机绝对路径。平台前提、中文路径、离线使用和排错见[各系统部署](docs/部署指南.md)，完整流程见[用户指南](docs/用户指南.md)。

## 继续已办事项

| 手头的问题 | 从这里查 |
| --- | --- |
| 查挂单原因、已退回的单据缺什么 | 用 `services(query="挂单原因")`，按单号和日期核对[报销流转](docs/报销操作速查.md#核对财务挂单与补件要求)中的原话 |
| 给原单补件 | [已审批单](docs/报销操作速查.md#审批完成后补录附件)先确认本机是否支持附件补录。[未提交草稿](docs/报销操作速查.md#补付款凭证订单或其他附件)单独核对 |
| 任务中断、结果不清楚 | 保留原请求和任务编号，从[用户指南](docs/用户指南.md)接续，避免重复提交 |

## 交给AI使用

安装生成`.local/client-configs/mcp.json`。DeepSeek等需要简明工具目录的客户端优先使用`mcp-compact.json`：仅暴露3个入口，按需发现全部业务；DSH配置默认使用此模式。将选定服务合并到支持stdio MCP的客户端。没有MCP的代理可以读取[AGENTS.md](AGENTS.md)，经同一CLI/JSON接口调用：

安装报告提供“打开报销工作台”“打开反馈台”和“启动DSH助手”入口。日常人工操作从报销工作台开始，不需要AI客户端或命令行。已有工作台可在安装时加`--review-workspace 工作台绝对路径`，须在`--data-dir`范围内。DSH入口使用项目独立覆盖层，需本机已安装DSH并配置自己的模型；其他代理继续用MCP或CLI。完整步骤见[部署指南](docs/部署指南.md#一次安装并接续反馈台)。

```json
{"method":"capabilities","params":{"intent":"materials"}}
```

将请求保存为JSON，再运行`sh tools/reimbursement.sh call --input /绝对路径/请求.json`；Windows使用`tools\reimbursement.cmd`。准确参数与MCP对应关系见`mcp/tool_catalog.json`。可直接让代理执行：“读取AGENTS.md，先完成材料和规则预检，按我指定的资料目录工作。”

## 能力与边界

| 能力 | 使用条件 |
| --- | --- |
| 材料归档、规则专项、离线计划、PDF | 本机安装及本单位有效规范 |
| 本地OCR | 显式`--with-ocr`；输出是待核对候选 |
| 远程OCR/总账 | 另外部署提供方，不依赖作者账号或服务器 |
| 科大财务网页 | 本机Edge接线、本人登录、逐动作实测；短信验证码本人填写 |
| 登记整批工作页 | Windows与macOS使用原生桥；跨设备业务和本人角色需各自现场验收；Linux不支持财务网页操作 |
| Excel清单与挂单理由汇总 | 本地依赖随安装提供，不需要专有表格创作运行时 |
| 手机采集 | 需本机配置设备通道 |

查看明细PDF与原生列表导出是两个独立操作。安装自检只使用合成材料，不登录财务、不批准真实单据。实测范围见[验证说明](docs/验证说明.md)。

## 文档与参与

- [各系统部署与升级](docs/部署指南.md)
- [配置说明与语言入口](docs/配置说明.md)
- [新用户完整流程](docs/用户指南.md) · [模式与场景](docs/模式与场景.md) · [OCR统一流程](docs/OCR统一流程.md)
- [整批流程与登记](docs/整批流程与登记.md)
- [贡献与本地测试](CONTRIBUTING.md) · [安全报告](SECURITY.md) · [发布维护](docs/发布维护.md)

公开仓库只含源码、空白配置和合成测试。案件、私人规范、账号、Cookie、凭据与运行记录留在用户本机，不应上传Issue、PR或发布附件。

## 许可证

项目原创代码和文档采用[AGPL-3.0-or-later](LICENSE)，允许使用、修改和再分发，附带相应源码与许可义务。通过网络提供修改后的版本时应按许可证向使用者提供对应源码。依赖PyMuPDF采用AGPL/商业双许可；其他依赖和模型各自适用原许可，见[第三方说明](THIRD_PARTY_NOTICES.md)。

## 更新与重复部署

`sh update.sh`检查版本，`sh update.sh --install`核验后在新目录安装；Windows使用`update.cmd`。旧目录保留已有案件和恢复现场，新工作使用新MCP片段。没有更新入口的旧版先手动核SHA下载本版一次。

`sh install.sh --config /绝对路径/deployment.local.json --plan`只读预览部署；配置可从`distribution/deployment.example.json`复制。完整范围及案件迁移限制见[部署指南](docs/部署指南.md)。

反馈台从`capabilities(intent="review") → material_review(action="list")`进入；已有工作台首次register绝对路径后open，材料目录与事件继续沿用。参数入口`assistant.py material-review open --workspace 工作台绝对路径`。状态与导出见[材料核对工作台](docs/材料核对工作台.md)。
