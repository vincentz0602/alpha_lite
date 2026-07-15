# Alpha Lite Asset Copilot 实现清单 v2

> 目标：DeepSeek 只生成注册 Action；后端校验、计算、落档和确认。测试日期固定为 `2026-07-15`。

## 1. 本阶段交付

### A. Action 协议

- 只接受 `CALL_TOOL`、`REQUEST_CLARIFICATION`、`REJECT_ACTION`、`PRESENT_RESULT`。
- 未注册工具一律转为 `system.reject_action`。
- 缺参数、非法日期和非法枚举一律转为 `system.request_clarification`。
- 模拟流程不得调用写入或写入草稿工具。
- “最近”由系统解析为最近30个自然日。

### B. 工具执行层

- 资产快照与归因：7个工具。
- 只读情景模拟：4个工具。
- 收益与数据质量：4个工具。
- 现金流草稿：分红、利息、外部入金/出金3个工具。
- 交易确认与系统动作：6个工具。

所有资产金额、收益、占比、模拟和质量检查都由确定性代码计算。DeepSeek 不参与数值计算。

### C. 收益口径

```text
投资收益 = 市场价格收益 + 汇率影响 + 分红 + 利息 + 费用税费
总资产变化 = 外部净入金 + 投资收益 + 未解释残差
```

- 外部入金/出金不属于投资收益。
- 卖出本金不属于收益。
- 已实现收益是市场收益子项，不重复加总。
- 分红和利息保留税前、税费和税后金额。

### D. Action 落档

- `agent_actions.jsonl`：候选动作校验结果、执行状态、风险策略、`result_ref` 和是否写业务数据。
- `agent_results.jsonl`：确定性工具结果。
- 澄清、拒绝、工具错误和结果展示同样落档。

### E. API

- `POST /api/copilot/actions/parse`：自然语言 → DeepSeek Action → 校验 → 执行。
- `POST /api/commands/parse`：正式非流式入口，复用同一严格 Action 链。
- `POST /api/commands/stream`：正式流式入口，实时返回 DeepSeek reasoning、Action JSON 与执行结果。
- `POST /api/copilot/actions/execute`：直接提交候选 Action，供 Debug 和自动化测试。
- `GET /api/copilot/actions/{request_id}`：查看完整 Action 链。
- `GET /api/copilot/results/{result_ref}`：查看原始工具结果。

## 2. 测试分层

| 层级 | 验证内容 | 是否调用模型 |
|---|---|---|
| L0 | Registry 完整性、Action schema、风险策略 | 否 |
| L1 | 快照、归因、收益、模拟、质量检查公式 | 否 |
| L2 | Action Engine、日志、`result_ref`、错误动作 | 否 |
| L3 | 38条 Prompt → tool_name + arguments | Mock/固定模型输出 |
| L4 | DeepSeek 在线评测 | 是，单独运行 |
| L5 | 原有资产、交易、分红功能回归 | 否 |

模型测试不比较回答文案，只比较 Action。业务工具测试不依赖模型，只比较确定性结果。

## 3. 完成标准

- 38个场景全部生成注册 Action 或明确澄清/拒绝 Action。
- 读查询和模拟不写入交易、估值、分红和现金流业务表。
- 所有工具结果均存在可读取的 `result_ref`。
- 工具失败不产生替代数字。
- 完整回归测试不新增失败项。
