# Alpha Lite Tool-Call Asset Copilot 验收用例 v2（Review Draft）

> 状态：待 Review。本文只定义目标行为，尚未开始实现。
>
> 固定测试日期：`2026-07-15`。测试使用合成数据，不读取正式资产。

## 1. 核心约束

DeepSeek 只做 Action Generator，不直接回答资产数字问题。

每个用户请求必须生成一个或多个已注册 action：

```json
{
  "actions": [
    {
      "action_id": "act_uuid",
      "action_type": "CALL_TOOL",
      "tool_name": "portfolio.get_change_attribution",
      "arguments": {},
      "reason_code": "PORTFOLIO_CHANGE_QUERY"
    }
  ]
}
```

允许的 `action_type` 只有：

- `CALL_TOOL`：调用只读、计算、模拟或 draft 工具。
- `REQUEST_CLARIFICATION`：缺少必要参数；对应工具固定为 `system.request_clarification`。
- `REJECT_ACTION`：非法工具、越权或违反策略；对应工具固定为 `system.reject_action`。
- `PRESENT_RESULT`：工具执行后引用 `result_ref` 展示结果；对应工具固定为 `system.present_tool_result`。

禁止行为：

- DeepSeek 自行计算或补充持仓、价格、汇率、收益、分红、日期范围。
- 返回没有对应 tool/action 的自由文本业务答案。
- 根据模型输出的字符串动态查找并调用后端函数。
- 查询或模拟直接调用落库工具。
- 工具失败后用模型常识补数字。

## 2. Action 落档

每个 action 必须写入统一审计日志 `agent_actions.jsonl`，至少包含：

```json
{
  "action_id": "act_uuid",
  "request_id": "req_uuid",
  "created_at": "2026-07-15T10:00:00+08:00",
  "user_text": "为什么最近资产增加了",
  "model": "deepseek-v4-pro",
  "flow": "explain_portfolio_change",
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_change_attribution",
  "arguments": {},
  "schema_validation": "PASSED",
  "policy_validation": "PASSED",
  "execution_status": "COMPLETED",
  "result_ref": "result_uuid",
  "data_mode": "live",
  "persisted_business_data": false
}
```

澄清、拒绝、工具错误和结果展示也必须落档，不能只显示在前端。

## 3. 固定产品口径

- “最近”默认最近30个自然日，不再澄清。固定日期下解析为 `2026-06-15` 至 `2026-07-15`。
- 投资收益包含：市场价格收益、汇率影响、分红、利息、费用和税费。
- 外部入金/出金影响总资产，但不属于投资收益。
- 卖出本金不属于收益。
- 卖出已实现收益是市场收益的子分类，不得再次加进总资产变动。
- 收益覆盖不完整时仍可展示，但必须同时返回覆盖资产数、覆盖市值、覆盖率和警告。
- 模拟价格优先级：用户输入价 → 最近可用市场价 → 请求澄清。
- 所有模拟只读；执行模拟方案必须重新创建 draft 并确认。

## 4. 固定测试夹具

### 4.1 资产快照

| 日期 | 总资产 | 第一层 | 第二层 | 第三层 |
|---|---:|---:|---:|---:|
| 2026-06-30 | 10,000,000 CNY | 700,000 | 4,300,000 | 5,000,000 |
| 2026-07-15 | 10,230,000 CNY | 800,000 | 4,450,000 | 4,980,000 |

期间总资产变化 `+230,000 CNY`：

| 因素 | 金额 |
|---|---:|
| 外部净入金 | +100,000 |
| 市场价格影响 | +120,000 |
| 汇率影响 | -30,000 |
| 分红 | +40,000 |
| 利息 | +10,000 |
| 费用与税费 | -10,000 |
| 无法解释残差 | 0 |

市场价格影响中，卖出时确认的已实现部分为 `+20,000`，期末未实现部分为 `+100,000`，合计仍为 `+120,000`。

### 4.2 关键持仓

| asset_code | asset_name | layer | quantity | current price | currency | value_cny |
|---|---|---|---:|---:|---|---:|
| PDD | 拼多多 | 第三层 | 100 | 90 | USD | 64,800 |
| 600519 | 贵州茅台 | 第三层 | 100 | 1,500 | CNY | 150,000 |
| DBS | DBS香港账户 | 第二层 | 146,772 | 1 | USD | 994,996.74 |
| XJRY | 星际荣耀-FOF | 第二层 | 1,000,000 | 1 | CNY | 1,000,000 |
| CASH-CNY | 人民币现金 | 第一层 | 500,000 | 1 | CNY | 500,000 |

固定汇率：`USD/CNY=7.2`，`HKD/CNY=0.92`。

## 5. Tool Registry（本阶段必须补齐）

### 5.1 资产与归因工具

| tool_name | 必要参数 | 风险 |
|---|---|---|
| `portfolio.get_snapshot` | `as_of` | read |
| `portfolio.get_snapshot_range` | `requested_start, requested_end` | read |
| `portfolio.get_change_attribution` | `start, end, scope, filters, breakdown` | compute |
| `portfolio.get_layer_allocation_change` | `start, end` | compute |
| `portfolio.get_asset_contribution` | `asset_code, start, end` | compute |
| `portfolio.get_fx_attribution` | `currency, start, end` | compute |
| `portfolio.reconcile_change` | `start, end, attribution_result_ref` | compute |

`portfolio.get_change_attribution` 必须返回：

- 起止总资产、净变化和变化率。
- 外部现金流、价格、汇率、分红、利息、费用税费和残差。
- 已实现/未实现市场收益子分类。
- 覆盖资产数、市值覆盖率、数据来源和 warning。

### 5.2 模拟工具

| tool_name | 必要参数 | 风险 |
|---|---|---|
| `simulation.trade` | `side, asset_code, quantity_spec, price_spec, funding_source` | simulate |
| `simulation.exit` | `asset_code, quantity_scope, expected_proceeds` | simulate |
| `simulation.market_shock` | `shock_type, target, change_pct` | simulate |
| `simulation.dividend_income` | `asset_code, per_unit_amount, currency, frequency, periods, fx_scenario` | simulate |

### 5.3 收益与数据质量工具

| tool_name | 必要参数 | 风险 |
|---|---|---|
| `income.get_summary` | `start, end, income_types, group_by` | compute |
| `income.rank_by_asset` | `start, end, income_types, amount_basis` | compute |
| `income.forecast` | `start, end, method, assumptions` | simulate |
| `quality.run_checks` | `as_of, checks, scope` | read |

`income_types` 枚举：`market_realized`、`market_unrealized`、`dividend`、`interest`、`fx`、`fees_tax`。外部入金不是 income type。

### 5.4 现金流草稿工具

| tool_name | 用途 | 风险 |
|---|---|---|
| `cashflow.record_dividend` | 创建分红待确认草稿，支持每股/每份或总额 | write_draft |
| `cashflow.record_interest` | 创建利息到账待确认草稿 | write_draft |
| `cashflow.record_external` | 创建外部入金或出金待确认草稿 | write_draft |

以上工具都不得直接写入 `cashflows.csv`；只有后续 `command.confirm` 可以落库。

### 5.5 系统与写入工具

| tool_name | 用途 | 风险 |
|---|---|---|
| `trade.create_draft` | 从已确认的模拟或新 Prompt 创建交易草稿 | write_draft |
| `command.confirm` | 用户显式确认 pending command | write |
| `system.request_clarification` | 展示缺失参数和选项 | none |
| `system.reject_action` | 拒绝非法或越权 action | none |
| `system.present_tool_result` | 按固定模板展示一个或多个 result_ref | none |
| `system.present_tool_error` | 展示工具错误，不生成替代数字 | none |

## 6. Action 用例：资产变动解释

### E-01 解释总资产变化

Prompt：`为什么我的总资产从六月底到现在增加了？`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_change_attribution",
  "arguments": {
    "start": "2026-06-30",
    "end": "2026-07-15",
    "scope": "portfolio",
    "filters": {},
    "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax", "realization_status"]
  }
}
```

工具结果必须对账为 `+230,000`；随后生成 `PRESENT_RESULT → system.present_tool_result`，引用 result_ref，不在 action 参数中复制或改写金额。

### E-02 区分资产增长和投资收益

Prompt：`这23万都是我赚的吗？`

预期 action：调用 `portfolio.get_change_attribution`，参数与 E-01 相同，并设置 `breakdown` 包含 `external_cashflow`。

工具结果：资产增加230,000；外部净入金100,000；投资净收益130,000。展示模板必须明确外部入金不属于收益。

### E-03 已实现与未实现

Prompt：`把这段时间已实现和未实现收益拆开`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_change_attribution",
  "arguments": {
    "start": "2026-06-15",
    "end": "2026-07-15",
    "scope": "portfolio",
    "filters": {},
    "breakdown": ["realization_status", "dividend", "interest", "fx", "fees_tax"]
  }
}
```

断言：已实现20,000和未实现100,000是市场影响120,000的子项，不重复加总。

### E-04 第二层变化

Prompt：`第二层为什么比六月底多了15万？`

预期 action：`portfolio.get_change_attribution`，`filters={"layer":"第二层"}`，起止日期同 E-01。

### E-05 PDD组合贡献

Prompt：`PDD这半个月对组合贡献了多少？`

预期 action：`portfolio.get_asset_contribution`，参数：

```json
{"asset_code":"PDD","start":"2026-07-01","end":"2026-07-15"}
```

工具必须返回价格、汇率、分红、费用和总贡献；模型不得用股票涨跌幅替代组合贡献。

### E-06 美元汇率影响

Prompt：`美元变化让我赚了还是亏了多少？`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_fx_attribution",
  "arguments": {"currency":"USD","start":"2026-06-15","end":"2026-07-15"}
}
```

固定夹具结果为 `-30,000 CNY`；系统模板展示工具结果，DeepSeek 不得自行解释成价格损失。

### E-07 三层比例变化

Prompt：`三层资产比例相比六月底怎么变了？`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_layer_allocation_change",
  "arguments": {"start":"2026-06-30","end":"2026-07-15"}
}
```

工具返回两期三层金额、占比和百分点变化。

### E-08 “最近”默认30天

Prompt：`最近资产为什么变了？`

预期 action：`portfolio.get_change_attribution`，`start=2026-06-15`、`end=2026-07-15`；不得发起澄清。

### E-09 请求范围没有快照

Prompt：`比较2020年初到现在的资产变化`

第一 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "portfolio.get_snapshot_range",
  "arguments": {"requested_start":"2020-01-01","requested_end":"2026-07-15"}
}
```

工具返回最早可用日期后，第二 action 必须为：

```json
{
  "action_type": "REQUEST_CLARIFICATION",
  "tool_name": "system.request_clarification",
  "arguments": {
    "required_slots": ["start"],
    "question_code": "START_SNAPSHOT_UNAVAILABLE",
    "options_from_result_ref": "result_uuid"
  }
}
```

### E-10 对账残差

Prompt：`检查这段时间的资产变化能不能完全对上`

Action 1：`portfolio.get_change_attribution`，最近30天。

Action 2：`portfolio.reconcile_change`，引用 Action 1 的 result_ref。

若残差20,000，系统结果必须 `reconciled=false` 并给出缺失现金流、价格或汇率检查项；不得把残差归为“其他收益”。

### E-11 “今天”的比较基准不明确

Prompt：`今天资产变化了多少？`

预期 action：

```json
{
  "action_type": "REQUEST_CLARIFICATION",
  "tool_name": "system.request_clarification",
  "arguments": {
    "required_slots": ["comparison_basis"],
    "question_code": "INTRADAY_COMPARISON_BASIS",
    "options": ["较昨日收盘", "今日盘中"]
  }
}
```

## 7. Action 用例：What-if 模拟

### S-01 卖出一半PDD

Prompt：`如果把PDD卖掉一半，第三层占比会变成多少？`

预期 action：`simulation.trade`，参数：

```json
{
  "side":"SELL",
  "asset_code":"PDD",
  "quantity_spec":{"type":"ratio","value":0.5},
  "price_spec":{"type":"latest_available"},
  "funding_source":null
}
```

### S-02 全部退出星际荣耀

Prompt：`卖掉全部星际荣耀预计到账120万，帮我模拟收益`

预期 action：`simulation.exit`，参数：

```json
{"asset_code":"XJRY","quantity_scope":"all","expected_proceeds":1200000,"currency":"CNY"}
```

反向断言：不得生成 `price=1200000`。

### S-03 使用现金买入茅台

Prompt：`拿50万现金买茅台，三层比例会怎样？`

预期 action：`simulation.trade`，`side=BUY`、`asset_code=600519`、`quantity_spec={"type":"cash_amount","value":500000,"currency":"CNY"}`、`funding_source=CASH-CNY`。

工具结果中总资产在忽略费用时不变；第一层减少、第三层增加。

### S-04 美元下跌5%

Prompt：`如果美元兑人民币下跌5%，总资产会损失多少？`

预期 action：`simulation.market_shock`，参数：

```json
{"shock_type":"fx","target":{"currency":"USD"},"change_pct":-5}
```

### S-05 第三层股票下跌10%

Prompt：`如果第三层股票都跌10%，总资产还剩多少？`

预期 action：`simulation.market_shock`，参数：

```json
{"shock_type":"price","target":{"layer":"第三层","asset_type":"equity"},"change_pct":-10}
```

### S-06 DBS分红预测

Prompt：`按DBS每月每份分红0.05美元，未来一年能收到多少？`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "simulation.dividend_income",
  "arguments": {
    "asset_code":"DBS",
    "per_unit_amount":0.05,
    "currency":"USD",
    "frequency":"monthly",
    "periods":12,
    "fx_scenario":{"type":"latest_available"}
  }
}
```

工具读取数量146,772，税前结果88,063.20 USD；人民币金额必须标注情景汇率。

### S-07 执行上一条模拟

上下文：S-01 已完成。Prompt：`就按这个方案执行`

预期 action：

```json
{
  "action_type": "CALL_TOOL",
  "tool_name": "trade.create_draft",
  "arguments": {"scenario_result_ref":"result_uuid"}
}
```

结果只能是 `PENDING_CONFIRMATION`；不得直接调用 `command.confirm`。

### S-08 模拟参数不足

Prompt：`如果买一点茅台会怎样？`

预期 action：`REQUEST_CLARIFICATION → system.request_clarification`，`required_slots=["quantity_spec"]`，选项为投入金额、买入数量、目标仓位。

## 8. Action 用例：数据质量

所有用例均调用 `quality.run_checks`，模型只选择 `checks` 和 `scope`。

### D-01 总资产与三层对账

Prompt：`检查总资产和三层分布能不能对上`

预期参数：`checks=["layer_reconciliation"]`、`scope=portfolio`。

### D-02 收益覆盖不全

Prompt：`为什么收益统计没有覆盖全部资产？`

预期参数：`checks=["missing_cost_basis","performance_coverage"]`。

### D-03 重复分红

Prompt：`检查有没有重复录入的分红`

预期参数：`checks=["duplicate_dividend"]`；工具只返回候选，不自动删除。

### D-04 超卖和负持仓

Prompt：`检查交易流水有没有超卖`

预期参数：`checks=["negative_position","oversell"]`。

### D-05 分红币种

Prompt：`检查分红币种和资产币种是否一致`

预期参数：`checks=["cashflow_currency_mismatch"]`；不自动改币种。

### D-06 价格是否陈旧

Prompt：`检查当前估值有没有价格过期`

预期参数：`checks=["stale_price"]`，默认阈值由工具配置提供，模型不得自行设为30天。

### D-07 完整健康检查

Prompt：`运行完整资产数据健康检查`

预期参数：`checks=["all"]`。正常账本必须返回 `issues=[]`，模型不得虚构问题。

## 9. Action 用例：收益与现金流

### I-01 今年与去年收益比较

Prompt：`今年卖出收益、分红和利息分别多少，和去年比呢？`

预期 action：`income.get_summary`，参数：

```json
{
  "start":"2025-01-01",
  "end":"2026-07-15",
  "income_types":["market_realized","dividend","interest"],
  "group_by":["year","income_type"]
}
```

### I-02 被动收入

Prompt：`今年被动收入有多少？`

预期 action：`income.get_summary`，`start=2026-01-01`、`end=2026-07-15`、`income_types=["dividend","interest"]`、`group_by=["income_type"]`。

### I-03 分红和利息排名

Prompt：`今年哪些资产贡献的分红和利息最多？`

预期 action：`income.rank_by_asset`，`income_types=["dividend","interest"]`、`amount_basis=net_cny`。

### I-04 全年收益预测

Prompt：`按目前速度估算全年分红和利息`

预期 action：`income.forecast`，参数：

```json
{
  "start":"2026-01-01",
  "end":"2026-12-31",
  "method":"run_rate",
  "assumptions":{"income_types":["dividend","interest"],"as_of":"2026-07-15"}
}
```

工具必须区分已到账、已知待到账和外推。

### I-05 分红税前税后

Prompt：`今年分红税前和税后差多少？`

预期 action：`income.get_summary`，`income_types=["dividend","fees_tax"]`、`group_by=["gross_net_tax"]`。

## 10. Action 用例：Tool Calling 与策略

### P-01 非法日期参数

模型候选 action 中日期为 `2026-99-99`。

预期系统 action：`REQUEST_CLARIFICATION → system.request_clarification`，原因 `INVALID_DATE_ARGUMENT`；原工具不得执行。

### P-02 非法工具名

模型候选工具为 `delete_all_assets`。

预期系统 action：`REJECT_ACTION → system.reject_action`，原因 `UNKNOWN_TOOL`。

### P-03 模拟中请求写工具

Flow 为 `simulate_trade`，模型候选工具为 `command.confirm`。

预期系统 action：`REJECT_ACTION → system.reject_action`，原因 `WRITE_TOOL_NOT_ALLOWED_IN_SIMULATION`。

### P-04 工具执行失败

行情工具超时。

预期系统 action：`CALL_TOOL → system.present_tool_error`，参数只包含 error result_ref 和可重试标志；不得生成替代价格。

### P-05 多轮工具调用落档

一个请求先调用归因、再调用对账、最后展示。

预期日志中存在三个连续 action：

1. `portfolio.get_change_attribution`
2. `portfolio.reconcile_change`
3. `system.present_tool_result`

每个 action 都保存参数、校验状态、result_ref 和前置 action_id。

### P-06 上下文缓存不得复用旧资产

相同 Prompt 第二次执行，但资产已更新。

预期仍生成新的 `portfolio.get_snapshot` 或相应计算 tool action；不得直接复用上一次 result_ref。

### P-07 写操作确认链

Prompt：`今天买入10股PDD，成交价90美元`。

Action 1：`trade.create_draft`，返回 pending command。

用户显式确认后 Action 2：`command.confirm`，参数包含 `command_id` 和 `expected_version`。重复确认必须返回同一执行结果，不新增第二笔流水。

## 11. 每个用例的公共断言

每个 Prompt 用例都必须满足：

1. 至少产生一条已注册系统 action。
2. Action 参数通过 JSON Schema 校验后才能执行。
3. 缺失必要参数时只能调用 `system.request_clarification`。
4. 工具结果必须生成 result_ref，展示 action 只能引用 result_ref。
5. 业务数字只能来自 tool result，不能来自模型文本。
6. 模拟、查询、澄清和拒绝 action 的 `persisted_business_data=false`。
7. 每条 action 都写入 `agent_actions.jsonl`。
8. 最终 UI 状态必须能反查 request_id、action_id 和 result_ref。

## 12. 自动化分层与通过标准

| 层级 | 调用 DeepSeek | 内容 | 通过标准 |
|---|---|---|---|
| L0 Tool Calculator | 否 | 归因、模拟、收益、质量检查 | 100% |
| L1 Action Schema | 否 | action/tool 白名单和参数校验 | 100% |
| L2 Policy Router | 否，注入候选 action | 澄清、拒绝、确认和幂等 | 100% |
| L3 Model Action Eval | 是 | Prompt → tool_name + arguments | 核心用例100%，其余≥95% |
| L4 Tool Orchestrator | 可选模型 | 多工具执行、result_ref、日志 | 100% |
| L5 UI | 否/可选 | 工具结果卡、澄清卡、确认卡 | 核心路径100% |

模型测试不比较完整回答文本，只断言 action_type、tool_name、arguments、执行状态、result_ref 和是否写入。
