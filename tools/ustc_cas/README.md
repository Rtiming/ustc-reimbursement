# 科大统一身份认证模块

`ustc_cas` 供校内应用复用统一身份认证页面的识别和登录等待。浏览器标签、已有会话和账号授权由调用方绑定。财务的 Windows 和 Mac 原生桥填写学校已有的账号框和密码框，等待学校原有的登录按钮启用后点击一次。学校前端负责验证、加密和跳转。宣广和二课沿用本人前台登录，业务系统各自负责回读用户身份。

## 调用

```python
from ustc_cas import observe, wait_for_owner_login

form = observe(page.evaluate, service="owner")
result = wait_for_owner_login(
    page,
    site="classroom",
    site_ready=lambda: page.evaluate(spec["ready"]),
)
```

`observe` 可以选择 `finance` 或 `owner`。`finance` 要求学校 HTTPS 统一认证入口及登记的财务回跳；`owner` 仅检查统一认证页。`wait_for_owner_login` 支持 `publicity`、`classroom`，核对登记的 HTTPS 主机和各自的业务用户标记。页面有验证码或二次验证时继续等本人操作。超时回执记录最后一个固定状态。

在安装正式工具的 Windows 上，从本机正式安装或独立克隆的仓库根目录运行。先用本项目统一接口查询案件和标签，按原有案件授权使用 `access ensure`。下面的低层恢复调用使用原案件、原标签、原申请号和原私有 access 回执。系统已确认 `login_submitted=true` 时会读取同目录的原认证意图，等 CAS 回跳，沿已核实的财务入口检查业务项目。人工核对现状可运行第一行。

```powershell
python tools/finance_access.py check --tab-id $TabId
python tools/finance_access.py ensure --case-id $CaseId --tab-id $TabId --request-id $RequestId --output $OriginalAccessReceipt --session-only
```

## 本人在原窗口完成二次验证后

保留原财务标签。本人在学校页面输入手机收到的验证码，或完成学校提供的手机确认。正式工具的 `access` 动作 `resume-login` 只核对原标签。填入原 `access ensure` 任务的 `job_id`，从该任务的 `result` 取名称为 `output.json` 的 `artifact_id`。每次新观察用新的 `request_id`，继续引用同一份原登录回执。

```json
{"method":"enqueue","params":{"case_id":"event_sample","operation":"access","parameters":{"action":"resume-login","tab_id":"原标签编号","job_id":"原登录任务编号","artifact_id":"原output.json的编号"},"request_id":"owner-check-01","execute":false}}
```

Windows 从正式检出运行 `tools/reimbursement.cmd call --input 请求JSON的绝对路径`，Mac 使用 `bash tools/reimbursement.sh call --input 请求JSON的绝对路径`。MCP 的 `reimbursement_access` 接受同名动作和参数。

`owner_login_pending` 表示仍在原认证页。`finance_home` 表示已回到财务门户。`ready` 与 `login_verified=true` 表示读到了报销业务项目标记。打开后还在门户时，本人可在同一标签进入智能报销后再次核对。`original_tab_loading` 表示标签正在加载、冻结或已卸载，核对会保持其当前状态。验证码由本人直接在学校页面处理。工具只回读状态。

复核要求原 `ensure` 已记录 `challenge_required` 或 `owner_interaction_required`，并带有同次原生浏览器和窗口绑定。旧版扩展产生的回执可能没有此绑定。浏览器主机换代后也无法验证原绑定，两种情况都会给出对应的状态。原始回执保持可查。

## 读取回执

| 观察 | 回执字段 | 含义 |
| --- | --- | --- |
| 控件 | `controls_ready`、`username_control_ready`、`password_control_ready` | 已找到可用用户名框、唯一可用的可见密码框和登录按钮 |
| 已有输入 | `username_ready`、`password_ready` | 只记录控件是否已有输入；浏览器自动填充还会在页内核对预期账号 |
| 按钮 | `login_enabled` | 学校原有登录按钮已启用。填写完成后会等页面处理输入事件，再核对页面及账号 |
| 凭据服务 | `verify-reference` 回执的 `ok`，本次执行的 `vault_credential_accessed` | 前者核对本机凭据可读且账号匹配；后者记录本次私有消费者是否实际取得凭据。未知时为 `null` |
| 派发 | `login_submitted` | 工具已调用学校页面的登录按钮。继续观察同一个请求和标签，等待稳定业务状态 |
| 业务身份 | 财务 `state=ready, login_verified=true`；本人流程 `state=site_ready, login_verified=true` | 业务站点已经独立确认身份。财务需读到报销业务项目标记 |

`challenge_required`、`login_error` 交本人处理。`wrong_login_service` 停在未登记的回跳。`auth_result_unknown` 保留原意图，先读原回执和原页面。

## 维护

`form.js` 定义只读表单识别，`native.js` 调用同一检查并填写已核对的登录框并调用原有按钮。`build_extension.py` 将该函数生成到现有 Native Messaging 工作脚本，Windows 与 Mac 可沿用原扩展升级流程。浏览器自动填充只向浏览器传预期账号的摘要。密码库路径沿用本机凭据服务与原生内存通道。活动资料目录仅保留适配入口和使用说明；原始账号、密码、会话、表单值和带票据的回跳地址都留在浏览器或受保护的消费进程。

本次新增模块用合成页面测试控件延迟、已填/空密码框、挑战、正式服务边界、只提交一次、业务身份回读与旧回执恢复。实际登录是否完成以当次设备的业务回读为准。
