# Alpha Lite Memory 索引

本目录保存 Alpha Lite 项目的长期 memory，包括项目标准、目录约定、接口规则、流程规范和需要跨会话保留的重要决策。这个索引只作为导航地图，具体规则放在对应子目录中。

## 目录地图

| 目录 | 用途 | 何时阅读 |
| --- | --- | --- |
| `common/` | 跨领域 memory 约定、仓库级组织规则和共享标准。 | 修改 memory 目录结构、命名规则，或处理跨 provider、portfolio、plans 的共享标准时。 |
| `provider/` | provider adapter 标准和 provider API 文档。 | 修改 provider adapter、数据类别、FMP/Tushare 字段、估值输入、持久化规则或应用层 provider 调用时。 |
| `portfolio/` | 组合领域标准，包括交易流水和成本法规则。 | 修改买卖记录、平均成本、已实现盈亏、持仓重建和组合工作流时。 |
| `plans/` | Alpha Lite 较大改造的架构和实施计划。 | 讨论或编排多步骤重构、迁移和功能建设计划时。 |

## 当前文件

| 文件 | 摘要 |
| --- | --- |
| [common/memory_plan_placement_rule.md](common/memory_plan_placement_rule.md) | 共享规则：memory 文档使用中文；只有 plans 目录下的 plan 文件可以日期开头；其他 memory 文件不能日期开头。 |
| [provider/adapter_standard.md](provider/adapter_standard.md) | Provider adapter 编码标准和应用层使用规则。 |
| [provider/fmp_api_doc.md](provider/fmp_api_doc.md) | FMP 端点、字段和派生估值基线。 |
| [provider/tushare_api_doc.md](provider/tushare_api_doc.md) | Tushare A 股/HK 日线价格接口和 token 规则。 |
| [portfolio/trade_ledger_standard.md](portfolio/trade_ledger_standard.md) | 交易记录 schema 和加权平均成本法。 |
| [plans/2026-05-30_alpha_lite_data_rebalance_plan.md](plans/2026-05-30_alpha_lite_data_rebalance_plan.md) | 数据层抽取、CSV 与 SQLite 评估，以及组合再平衡历史计划。 |
| [plans/2026-05-31_ai_hedge_fund_fmp_agent_plan.md](plans/2026-05-31_ai_hedge_fund_fmp_agent_plan.md) | 简化计划：先扩展 provider，持久化 provider 数据，再新增独立美股 agent 页面。 |
| [plans/2026-05-31_agent_storage_module_refactor_plan.md](plans/2026-05-31_agent_storage_module_refactor_plan.md) | 重构计划：将 agents 和 storage 从 asset 中拆出，形成 asset、agents、providers、storage 平级模块。 |

## 使用方式

- 从任务所属目录开始阅读。
- 共享约定放在 `common/`，不要放在具体领域目录。
- plan 只能放在 `plans/`，不能放在 `provider/`、`portfolio/` 或 repo 级 memory 根目录。
- 修改相关源代码前，先阅读对应子目录的标准或 API 文档。
- 如果某个领域还没有目录，只有在它产生长期规则时再创建聚焦的 `index.md` 或标准文档。
- 顶层索引保持简短，细节写到对应子目录中。

## 维护规则

- 当约定、API 合同、工作流或领域规则需要跨会话保留时，更新 memory 文档。
- 不要把密钥写入 memory 文件。可以记录 token 文件位置，但不能记录 token 值。
- 运行时代码仍然是实现细节的权威来源；memory 文件只记录目标标准和长期决策。
