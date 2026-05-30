# Alpha Lite 数据层与调仓功能重构计划

日期：2026-05-30

状态：讨论稿

## 实现目标

- 将当前 `asset/` 内的数据层剥离出来，统一放到 `alpha_lite/data/`。
- 为资产估值、交易流水、组合定义、provider 缓存和后续投资组合工作流提供一套共享的本地数据底座。
- 新 schema 必须覆盖当前已有能力，而不是只服务新增调仓：资产分层、现金/基金/固收/股票、估值历史、交易流水、收益曲线、provider 历史行情、FX、缓存和清理操作都要纳入。
- 评估当前 CSV 是否仍然够用，或者是否需要把 SQLite 作为本地标准存储。
- 在现有股票 `BUY`/`SELL` 交易流水之上，扩展 group 级别的调仓工作流。
- 支持对一个 group 做一次性完整调整，例如 `PDD + BTG`，包含目标权重、生成的交易指令、执行记录、个人思考和备注。
- 支持像 Excel 表一样回看调仓历史：后续可以排序、筛选、导出。

## 当前架构观察

- `asset/storage/manager.py` 是当前基于文件的数据层。
- 运行数据存储在 `ONEDRIVE_DIR` 下，包括 `valuations.csv`、`trades.csv`、`snapshots.csv`、provider 缓存 CSV，以及 `portfolio_groups.json` 等 JSON 文件。
- 股票买入/卖出已经通过 `trades.csv` 和 `asset/app/api.py` 下的 API 支持。
- 股票持仓会从交易流水按加权平均成本重建，然后同步回 `valuations.csv`。
- group 配置已经通过 `portfolio_groups.json` 和 `/api/portfolio-groups` 支持。
- 收益页面已经能针对选中的 group 计算目标权重和建议买卖数量，但“调仓”本身还没有作为一等事件被持久化。
- 当前还有 `fee_policy.json`、`cashflows.csv`、`historical_prices.csv`、`historical_fx.csv`、`cached_prices.csv`、`trade_undo_stack.json`、`trade_redo_stack.json` 和 `trade_action_log.jsonl` 等数据对象，新数据层需要明确归属。
- provider 侧已经有统一的 `DataRequest`/`ProviderResult` 契约，支持 `PRICE`、`FX`、`POSITIONS`、`PROFILE`、财报、关键指标、分析师预期、DCF 和反向 DCF 等类别。
- 当前 API 里还有短 TTL 的 `_provider_cache` 内存缓存，`/api/cache/clear` 会同时清理内存缓存和本地价格/FX 缓存文件。

## 建议目标架构

```text
alpha_lite/
  data/
    __init__.py
    config.py
    repository.py
    schemas.py
    migrations/
    stores/
      csv_store.py
      sqlite_store.py
    services/
      asset_repository.py
      trade_repository.py
      group_repository.py
      rebalance_repository.py
      market_cache_repository.py
  asset/
    app/
    domain/
    scripts/
    report/
```

设计原则：`asset/` 变成应用层和领域层。它应该向 `data/` 请求持久化读写，而不是直接知道具体 CSV 路径。`providers/` 仍然作为上游市场数据层，继续遵守 `DataRequest + registry.fetch(...)` 的调用约定。

## 数据层边界

`alpha_lite/data/` 负责：

- 解析存储位置，并兼容当前 `ONEDRIVE_DIR`。
- 初始化文件或数据库。
- 管理备份和迁移策略。
- 定义资产、交易、group、调仓计划、调仓执行和市场数据缓存的类型化 schema。
- 向 API 和 domain 代码提供 repository 方法。

`asset/` 负责：

- FastAPI 接口。
- UI 静态文件。
- 投资组合分析和展示逻辑。
- 工作流编排，例如把一次调仓决策转换成交易流水。

`providers/` 负责：

- 外部市场数据适配器。
- provider 缓存输入和标准化 provider 响应契约。

## CSV 与 SQLite 评估

### 继续使用 CSV 的适用条件

- 数据量仍然较小。
- 手工查看和编辑数据很重要。
- 同一时间只有一个本地写入者。
- 系统主要是追加行，并用 pandas 重算视图。
- OneDrive 同步友好性比事务保证更重要。

### 引入 SQLite 变得有价值的条件

- 调仓历史成为一等功能，并且需要关联 group、目标快照、生成订单、执行交易和备注。
- 需要为表格式回看页面提供可靠的多表查询。
- 一次调仓需要同时创建多条交易流水和一个调仓事件，并希望整体原子写入。
- 希望使用 schema migration 和约束，而不是不断给 CSV 临时加列。
- 历史记录增长后，需要筛选、排序、分页。
- 希望减少 UI 并发操作或部分写入造成的数据损坏风险。

### 建议结论

马上引入 repository 抽象，但存储迁移分两步进行：

1. 初期保留 CSV/JSON 作为后端，把所有文件逻辑移动到 `alpha_lite/data/stores/csv_store.py`。
2. 在实现调仓事件时或调仓事件稳定后，把 SQLite 加为优先后端，因为调仓天然是关系型数据，并且受益于事务。

这样可以避免在产品工作流还没完全确定前进行大规模存储迁移，同时也能阻止新功能继续直接绑定 CSV 内部结构。

## 当前能力覆盖清单

新 schema 需要覆盖这些现有能力，并为后续调仓扩展留好连接点：

| 能力域 | 当前存储/实现 | 新数据层归属 | 说明 |
| --- | --- | --- | --- |
| 资产定义 | `assets_config.json` | `asset_master`、`asset_aliases` | 定义代码、名称、层级、市场、币种，保留默认资产初始化能力。 |
| 资产分层 | UI 下拉和 `layer` 字段 | `asset_layers` | 覆盖第一层、第二层、第三层，后续可扩展排序、说明和目标区间。 |
| 资产类型 | UI 下拉和 `asset_type` 字段 | `asset_types` 或枚举字段 | 覆盖股票、现金/流动性、基金、固定收益。 |
| 当前资产明细 | `valuations.csv` 最新行 | `asset_valuations` + 当前视图 | 保存数量、价格、FX、CNY 价值，也能还原历史。 |
| 股票交易流水 | `trades.csv` | `trades` | `BUY`、`SELL`、内部 `RESET`，作为股票持仓和成本的事实来源。 |
| 平均成本/已实现盈亏 | 从 `trades.csv` 重算 | 派生视图/查询 | 不建议直接存为主数据；可缓存为快照。 |
| 投资组合快照 | `snapshots.csv` 和收益曲线计算 | `portfolio_snapshots`、`portfolio_snapshot_holdings` | 保存总资产、成本、未实现/已实现盈亏、费用和持仓明细。 |
| 现金流 | `cashflows.csv` | `cashflows` | 覆盖薪资、分红、转入转出等现金流记录。 |
| 费用策略 | `fee_policy.json` | `fee_policies`、`fee_policy_rules` | 保留当前默认关闭估算、手工录入费用的规则。 |
| group 定义 | `portfolio_groups.json` | `portfolio_groups`、`portfolio_group_members` | 保存 group 名称、成员和目标权重。 |
| group 调仓 | 当前只在页面临时计算 | `rebalance_events`、`rebalance_targets`、`rebalance_orders`、`rebalance_notes` | 新增一等调仓事件，支持保存思考和回看。 |
| 撤销/反撤销 | `trade_undo_stack.json`、`trade_redo_stack.json` | `operation_history`、`operation_snapshots` | 覆盖交易和未来调仓的可撤销操作。 |
| 操作审计 | `trade_action_log.jsonl` | `operation_log` | 保存 undo/redo 和关键写入行为。 |
| provider 请求 | `DataRequest` | `provider_requests` | 记录 category、symbol、market、asset_type、as_of、fields、params。 |
| provider 结果 | `ProviderResult` | `provider_results` | 记录来源、成功/失败、raw、warnings、error。 |
| 历史价格 | `historical_prices.csv`、provider 拉取 | `market_prices` | 覆盖 US、A股、港股历史收盘价和实时价。 |
| 历史汇率 | `historical_fx.csv`、provider 拉取 | `fx_rates` | 覆盖 USD/CNY、HKD/CNY 和反向换算。 |
| 短期 provider 缓存 | `_provider_cache` | 内存 cache + `provider_cache_entries` | 保留 TTL 语义，可持久化最近请求。 |
| mock 价格缓存 | `cached_prices.csv` | `mock_price_cache` 或并入 `market_prices` | 覆盖开发 fallback 价格和 FX。 |
| 缓存清理 | `/api/cache/clear` | `cache_operations` + repository 方法 | 记录清理范围、删除对象和时间。 |

## 数据模型设计

建议采用“核心事实表 + 派生视图 + provider 原始结果”的结构。核心事实表用于写入和审计，派生视图用于页面读取，provider 原始结果用于追溯数据来源。

### 一、资产与分层

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `asset_layers` | `id`、`code`、`name`、`description`、`sort_order`、`is_active` | 定义资产层级，例如第一层、第二层、第三层。当前 UI 文案可以拆成 `code=layer_1`、`name=第一层`、`description=绝对防御与备用金水库`。 |
| `asset_types` | `id`、`code`、`name`、`description`、`is_tradeable` | 定义 `stock`、`cash_liquidity`、`fund`、`fixed_income`。`is_tradeable=true` 的类型才进入股票交易流水。 |
| `asset_master` | `asset_id`、`asset_code`、`asset_name`、`asset_type_code`、`layer_code`、`market`、`currency`、`status`、`created_at`、`updated_at` | 资产主数据，替代 `assets_config.json` 和散落在估值行里的资产名称/类型信息。 |
| `asset_aliases` | `alias`、`asset_id`、`source`、`note` | 解决 `BTG`/`B2G`、`0700`/`0700.HK`、`600519`/`600519.SH` 等显示和 provider 代码差异。 |

设计规则：

- `asset_master.asset_code` 是系统内标准代码，页面和交易流水优先展示它。
- provider 特定代码不要直接污染主代码，放到 `asset_aliases` 或 provider 请求参数里。
- 资产层级和资产类型独立建表，避免以后新增第四层或新类型时改很多 UI 和 CSV 列。

### 二、估值、快照和现金流

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `asset_valuations` | `valuation_id`、`valuation_date`、`asset_id`、`quantity`、`price`、`currency`、`fx_rate`、`value_cny`、`price_source`、`fx_source`、`source_type`、`source_ref`、`created_at` | 覆盖当前 `valuations.csv`。同时支持手工录入、交易同步、provider 刷新和报表导入。 |
| `portfolio_snapshots` | `snapshot_id`、`snapshot_date`、`total_cny`、`total_usd`、`total_hkd`、`cny_usd`、`cny_hkd`、`cost_basis_cny`、`unrealized_pnl_cny`、`realized_pnl_cny`、`net_pnl_cny`、`total_fees_cny`、`created_at` | 覆盖 `snapshots.csv` 和收益曲线总览。 |
| `portfolio_snapshot_holdings` | `snapshot_id`、`asset_id`、`quantity`、`close_price`、`fx_rate`、`market_value_cny`、`cost_basis_cny`、`unrealized_pnl_cny`、`price_source`、`fx_source`、`warnings_json` | 保存收益曲线中每个日期的持仓明细，避免每次都从长交易流水重放。 |
| `cashflows` | `cashflow_id`、`cashflow_date`、`cashflow_type`、`asset_id`、`currency`、`amount_local`、`fx_rate`、`amount_cny`、`notes`、`created_at` | 覆盖 `cashflows.csv`，支持工资、分红、入金、出金、利息等。 |

设计规则：

- `asset_valuations` 可以保存所有资产类型；股票的当前数量优先由 `trades` 重建，再同步写入估值行。
- `portfolio_snapshots` 是组合级聚合，不替代 `asset_valuations` 和 `trades`。
- 对于股票收益曲线，原始事实仍是 `trades`；快照表是可重建缓存，但保留后能提高回看速度。

### 三、股票交易与成本

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `trades` | `trade_id`、`uid`、`trade_date`、`asset_id`、`asset_code`、`asset_name`、`market`、`currency`、`side`、`quantity`、`price`、`fee`、`tax`、`fee_source`、`fx_rate`、`gross_local`、`net_local`、`gross_cny`、`net_cny`、`notes`、`source_type`、`source_ref`、`created_at`、`updated_at` | 覆盖当前 `trades.csv`。保留 `uid` 作为外部兼容键。 |
| `position_lots_or_cost_events` | `event_id`、`trade_id`、`asset_id`、`method`、`quantity_after`、`cost_local_after`、`realized_pnl_local`、`warnings_json` | 可选表，用于缓存加权平均成本重算结果；不是第一阶段必须。 |
| `fee_policies` | `policy_id`、`version`、`enabled`、`estimate_when_fee_zero`、`created_at`、`updated_at` | 覆盖 `fee_policy.json` 顶层配置。 |
| `fee_policy_rules` | `rule_id`、`policy_id`、`market`、`currency`、`rate`、`minimum`、`maximum`、`tax_rule_json` | 覆盖当前按 `market|currency` 配置的费用估算规则。 |

设计规则：

- `trades.side` 支持 `BUY`、`SELL`、`RESET`。`RESET` 仍然是内部操作，用于资产编辑器和交易流水收敛。
- `source_type` 用于区分 `manual`、`asset_reset`、`bootstrap`、`rebalance_execution`、`broker_import`。
- 买卖后的持仓数量、平均成本和已实现盈亏默认实时从 `trades` 重算；如果性能不够，再启用成本事件缓存表。

### 四、group 与调仓

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `portfolio_groups` | `group_id`、`name`、`description`、`status`、`created_at`、`updated_at` | 覆盖 `portfolio_groups.json` 的 group 定义。 |
| `portfolio_group_members` | `group_member_id`、`group_id`、`asset_id`、`asset_code`、`target_pct`、`sort_order`、`created_at`、`updated_at` | 保存 group 成员和当前目标权重。 |
| `rebalance_events` | `rebalance_id`、`event_date`、`group_id`、`group_name_snapshot`、`status`、`total_value_cny`、`cash_adjustment_cny`、`fee_assumption_json`、`reason`、`thesis`、`risk`、`expected_holding_period`、`post_review`、`tags_json`、`created_at`、`updated_at` | 一次完整 group 调仓决策和思考记录。 |
| `rebalance_notes` | `note_id`、`rebalance_id`、`note_type`、`content`、`created_at`、`updated_at` | 保存更像日志/Excel 备注的多条思考记录，例如调仓前判断、执行后观察、复盘补充。 |
| `rebalance_targets` | `target_id`、`rebalance_id`、`asset_id`、`asset_code`、`asset_name_snapshot`、`current_quantity`、`current_price`、`fx_rate`、`current_value_cny`、`current_pct`、`target_pct`、`target_value_cny`、`delta_value_cny` | 保存决策时每个成员的完整快照，避免 group 后续变化改写历史。 |
| `rebalance_orders` | `order_id`、`rebalance_id`、`asset_id`、`asset_code`、`side`、`suggested_quantity`、`executed_quantity`、`suggested_price`、`executed_price`、`estimated_fee`、`estimated_tax`、`trade_value_cny`、`status`、`trade_uid`、`notes` | 保存建议订单和执行结果，执行后通过 `trade_uid` 关联 `trades.uid`。 |

设计规则：

- `portfolio_group_members` 表示“当前 group 设置”；`rebalance_targets` 表示“某次调仓当时的 group 快照”。两者不能混用。
- 保存调仓计划不应该写入 `trades`；只有执行调仓时才生成交易流水。
- 执行调仓时必须整体成功或整体失败，尤其是同一个 group 内同时有多条 BUY/SELL 时。

### 五、provider 历史信息与缓存

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `provider_requests` | `request_id`、`category`、`symbol`、`market`、`asset_type`、`currency`、`target_currency`、`as_of`、`period`、`limit`、`fields_json`、`params_json`、`allowed_provider_ids_json`、`cache_key`、`created_at` | 按 `DataRequest` 结构记录请求，便于追踪同一份价格/财报数据从哪里来。 |
| `provider_results` | `result_id`、`request_id`、`provider_id`、`ok`、`as_of`、`data_json`、`raw_json`、`warnings_json`、`error`、`fetched_at`、`expires_at` | 按 `ProviderResult` 结构记录结果，既支持成功数据，也支持失败原因。 |
| `market_prices` | `price_id`、`asset_id`、`symbol`、`market`、`currency`、`price_date`、`price_kind`、`open`、`high`、`low`、`close`、`price`、`volume`、`provider_id`、`request_id`、`raw_json`、`error`、`created_at` | 覆盖 `historical_prices.csv`，同时支持 previous close、live quote 和未来 OHLC。 |
| `fx_rates` | `fx_id`、`base_currency`、`quote_currency`、`rate_date`、`rate_kind`、`close`、`rate`、`provider_id`、`request_id`、`derived_from`、`raw_json`、`error`、`created_at` | 覆盖 `historical_fx.csv`，支持直接汇率和反向推导。 |
| `provider_cache_entries` | `cache_key`、`request_id`、`result_id`、`scope`、`ttl_seconds`、`created_at`、`expires_at`、`last_hit_at`、`hit_count` | 持久化 provider cache 元数据；内存 `_provider_cache` 可以继续作为进程级加速。 |
| `mock_price_cache` | `cache_date`、`asset_code`、`price`、`usd_cny`、`hkd_cny`、`created_at` | 兼容当前 `cached_prices.csv` 的 mock fallback 数据；也可以迁移进 `market_prices` 和 `fx_rates` 后废弃。 |
| `cache_operations` | `operation_id`、`operation_type`、`scope`、`deleted_objects_json`、`memory_cache_cleared`、`created_at`、`notes` | 记录 `/api/cache/clear` 这类缓存清理行为，方便回看“为什么突然重新拉取”。 |

设计规则：

- `provider_requests` 和 `provider_results` 保存通用 provider 事实；`market_prices` 和 `fx_rates` 是面向资产估值的规范化结果。
- 对 FMP 财报、profile、DCF、分析师预期等非价格类数据，先保存在 `provider_results.data_json/raw_json`，后续如果页面需要结构化分析，再拆专门表。
- 缓存清理不应该只删除文件，还应该有一条 `cache_operations` 记录，尤其当价格来源影响调仓判断时。
- 内存缓存仍然保留 TTL 策略，例如 previous close 300 秒、live 60 秒；SQLite 负责跨进程和可追溯缓存。

### 六、操作历史、备份和迁移

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `operation_history` | `operation_id`、`operation_type`、`status`、`summary`、`actor`、`created_at`、`undone_at`、`redone_at` | 替代 `trade_undo_stack.json`、`trade_redo_stack.json` 的操作级索引。 |
| `operation_snapshots` | `snapshot_id`、`operation_id`、`phase`、`object_type`、`object_id`、`payload_json` | 保存操作前/后的关键对象快照，用于 undo/redo。 |
| `operation_log` | `log_id`、`operation_id`、`event`、`message`、`payload_json`、`created_at` | 替代 `trade_action_log.jsonl`，保留审计流水。 |
| `data_migrations` | `migration_id`、`name`、`from_version`、`to_version`、`status`、`started_at`、`finished_at`、`error` | 记录 CSV/JSON 到 SQLite、以及后续 schema 版本迁移。 |
| `file_backups` | `backup_id`、`source_path`、`backup_path`、`reason`、`operation_id`、`created_at` | 保留当前 `_backup()` 的能力，但让备份可查询。 |

设计规则：

- 第一阶段可以继续物理备份 CSV/JSON；SQLite 阶段也要保留导出/备份能力。
- undo/redo 应从“保存整段 CSV 文本”升级为“操作级快照”，这样未来可以覆盖调仓、缓存、资产编辑等更多对象。
- 迁移必须可重复检查：导入数量、跳过数量、错误详情都要写入 `data_migrations`。

## 表设计优先级

第一批必须落地：

| 优先级 | 表 | 原因 |
| --- | --- | --- |
| P0 | `asset_layers`、`asset_types`、`asset_master`、`asset_valuations` | 覆盖当前几层资产和资产明细。 |
| P0 | `trades`、`fee_policies`、`fee_policy_rules` | 覆盖股票买卖、平均成本和费用策略。 |
| P0 | `portfolio_groups`、`portfolio_group_members` | 覆盖现有 group 设置。 |
| P0 | `provider_requests`、`provider_results`、`market_prices`、`fx_rates`、`provider_cache_entries` | 覆盖 provider 历史数据与缓存。 |
| P1 | `rebalance_events`、`rebalance_notes`、`rebalance_targets`、`rebalance_orders` | 支持新调仓功能和调仓思考回看。 |
| P1 | `portfolio_snapshots`、`portfolio_snapshot_holdings` | 提升收益曲线和历史回看能力。 |
| P1 | `operation_history`、`operation_snapshots`、`operation_log` | 统一 undo/redo 和审计。 |
| P2 | `cashflows`、`cache_operations`、`data_migrations`、`file_backups`、`asset_aliases` | 补齐现金流、清理记录、迁移和代码别名。 |

如果要尽快讨论和实现，建议先把 P0 表作为数据层抽离目标，把 P1 表作为调仓功能目标，把 P2 表作为迁移完善目标。

## 调仓工作流设计

### 状态

- `DRAFT`：已计算目标和建议订单，但尚未执行。
- `PLANNED`：用户保存了调仓计划和思考。
- `EXECUTED`：生成订单已写入交易流水，或已手动匹配到真实交易。
- `CANCELLED`：计划已放弃，但保留用于回看。
- `REVIEWED`：已补充事后复盘。

### 用户流程

1. 用户打开 group 调仓视图。
2. 用户选择一个 group，例如 `PDD + BTG`。
3. 系统加载当前持仓、最新价格、汇率、当前权重和目标权重。
4. 用户调整目标权重和费用假设。
5. 系统计算建议订单。
6. 用户记录思考：为什么调、估值判断、风险、预计持有周期和可选标签。
7. 用户保存一条调仓事件。
8. 用户可以只保留计划，也可以把全部生成订单执行为交易流水。
9. 后续用户在表格中回看所有调仓事件，并打开单条详情。

### 完整 group 调整规则

一次 group 调仓应该基于快照，并且自包含：

- 捕获决策时的每个 group 成员。
- 捕获 group 总市值，统一折算为 CNY。
- 捕获每个成员的当前权重和目标权重。
- 为每个成员生成一个建议动作：`BUY`、`SELL` 或 `HOLD`。
- 执行时，所有生成的 `BUY`/`SELL` 交易应在一个事务中写入；如果失败则整体回滚。
- 即使后续 group 定义发生变化，也保留当时的原始目标快照。

## API 计划

在 repository 抽象完成后，增加这些接口：

| 方法 | 接口 | 用途 |
| --- | --- | --- |
| `GET` | `/api/rebalances` | 以表格形式列出调仓事件。 |
| `POST` | `/api/rebalances/preview` | 只计算 group 调仓建议，不保存。 |
| `POST` | `/api/rebalances` | 保存一条带备注和思考的调仓计划。 |
| `GET` | `/api/rebalances/{id}` | 查看单次调仓事件、目标和订单。 |
| `POST` | `/api/rebalances/{id}/execute` | 将已保存订单转换成交易流水。 |
| `PATCH` | `/api/rebalances/{id}` | 更新备注、状态、复盘或标签。 |
| `POST` | `/api/rebalances/{id}/cancel` | 将计划标记为取消。 |

## UI 计划

- 增加 `调仓记录` 表格视图，列包括：日期、group、状态、总市值、买入金额、卖出金额、主要原因、标签和更新时间。
- 为单条调仓事件增加详情抽屉或详情页。
- 保留现有目标权重表，但增加决策备注、保存计划和执行计划操作。
- 先支持表格式回看；导出 CSV/XLSX 可以作为后续增强。
- 已执行订单要能清晰关联到交易流水行。

## 迁移计划

### 第一阶段：无行为变化地抽离数据层

- 创建 `alpha_lite/data/` package。
- 将存储路径、CSV 安全读写、备份和 JSON helper 收到 repository 后面。
- 保持现有 CSV/JSON 文件名和 `ONEDRIVE_DIR` 位置不变。
- 更新 `asset/app/api.py` 和 `asset/domain/analyzer.py`，改为调用 repository，而不是直接读写路径。
- 为当前 CSV 文件的 repository 行为增加测试。

### 第二阶段：在 CSV 后端上增加调仓领域

- 如果此时还没有采用 SQLite，先增加 `rebalance_events.csv` 或 `rebalance_events.jsonl`，以及 `rebalance_orders.csv`。
- 增加预览和保存接口。
- 增加调仓历史表格 UI。
- 保持执行为可选动作；保存计划不应该直接改动交易流水。

### 第三阶段：引入 SQLite 后端

- 增加 `alpha_lite/data/stores/sqlite_store.py`。
- 增加从现有 CSV/JSON 文件迁移到 SQLite 的流程。
- 保留 CSV 导出，用于检查和备份。
- 用配置控制后端选择，例如 `ALPHA_LITE_DATA_BACKEND=csv|sqlite`。
- 在真实数据迁移验证完成前，默认仍然使用 CSV。

### 第四阶段：原子化执行调仓

- 在一个 repository 事务中执行全部 group 订单。
- 插入交易流水，并把交易流水关联回调仓事件。
- 执行后重新计算并同步股票持仓。
- 在调仓事件级别记录 undo/redo 元数据，而不只是保存原始 trade 状态。

## 测试方案

测试目标：数据层重构前后，当前已有能力的结果必须完全一致。新增 schema 和 repository 只能改变内部组织方式，不能改变现有 API 返回、计算结果、排序规则、字段含义和缓存语义。

### 一、黄金数据集

先从当前 `ONEDRIVE_DIR` 复制一份只读黄金数据集，覆盖这些文件：

- `assets_config.json`
- `valuations.csv`
- `trades.csv`
- `snapshots.csv`
- `portfolio_groups.json`
- `fee_policy.json`
- `cashflows.csv`
- `historical_prices.csv`
- `historical_fx.csv`
- `cached_prices.csv`
- `trade_undo_stack.json`
- `trade_redo_stack.json`
- `trade_action_log.jsonl`

黄金数据集要至少包含：三层资产、现金/基金/固收/股票、USD/HKD/CNY 三种币种、A股/港股/美股、PDD/BTG group、至少一笔 BUY、一笔 SELL、一笔 RESET、一条 provider 成功缓存、一条 provider 失败记录或错误回退样例。

### 二、迁移一致性测试

| 测试项 | 校验方式 | 通过标准 |
| --- | --- | --- |
| 文件到 repository 读取 | 用旧 `StorageManager` 和新 repository 分别读取同一黄金数据 | 规范化后行数、主键、字段值完全一致。 |
| CSV/JSON 到 SQLite 导入 | 将黄金数据导入 SQLite，再导出为兼容 CSV/JSON | 排序和类型规范化后，与原始文件完全一致。 |
| 日期和代码类型 | 检查 `600519`、`0700.HK`、日期字符串、uid | 不出现数字代码被转成整数、日期格式漂移、uid 丢失。 |
| 空值处理 | 比较空字符串、NaN、None 的输出 | API 输出保持当前行为，不能把前端依赖的空字符串改成 null。 |
| 备份行为 | 执行一次写入前备份 | 备份文件存在，内容与写入前一致。 |

比较时允许内部字段类型更严格，但对外输出必须和当前结果一致。对于浮点数，当前已四舍五入的字段必须逐字一致；未显式 round 的中间值允许使用固定精度比较，例如 $10^{-8}$。

### 三、现有 API 回归测试

每个 API 都要在同一黄金数据上跑旧实现和新 repository 实现，并保存 JSON snapshot 对比：

| API | 需要校验的重点 |
| --- | --- |
| `GET /api/assets` | 最新资产去重规则、排序前后字段、`asset_code`、`value_cny`、空值。 |
| `POST /api/assets` | 手工保存资产、股票 `RESET` 行生成、`valuations` 同步结果。 |
| `DELETE /api/assets/{uid}` | 删除资产后估值文件和交易同步结果。 |
| `GET /api/assets/history` | 历史估值、layer 规范化、`before_latest_reset` 标记。 |
| `POST /api/assets/fx` | 全局 FX 更新后外币资产 CNY 价值完全一致。 |
| `GET /api/assets/current-prices` | 当前价、成本价、收益、价格来源、FX 来源、错误字段。 |
| `GET /api/fx/latest` | USD/CNY、CNY/USD、HKD/CNY、CNY/HKD 输出结构。 |
| `GET /api/trades` | 交易排序、字段、asset_code 过滤。 |
| `POST /api/trades` | BUY/SELL 写入、费用字段、净额、同步资产行、undo 记录。 |
| `DELETE /api/trades/id/{uid}` | 删除交易、重算持仓、undo 记录。 |
| `GET /api/trades/position-summary` | 持仓数量、平均成本、已实现盈亏、warnings。 |
| `GET /api/trades/history` | undo/redo 数量和 latest action。 |
| `POST /api/trades/undo` | 回滚后 `trades` 和 `valuations` 完全恢复。 |
| `POST /api/trades/redo` | 反撤销后结果完全恢复。 |
| `POST /api/trades/bootstrap-from-assets` | 已有交易跳过、非股票跳过、bootstrap 行内容。 |
| `GET /api/portfolio/timeseries` | daily/weekly 聚合、持仓明细、收益、费用、provider fallback。 |
| `GET /api/fee-policy` | 默认策略和已有策略读取一致。 |
| `POST /api/fee-policy` | 写入 JSON/repository 后读取一致。 |
| `GET /api/portfolio-groups` | 默认 group 和已有 group 读取一致。 |
| `POST /api/portfolio-groups` | group id、成员去重、target_pct round 规则一致。 |
| `POST /api/cache/clear` | 内存缓存清理、本地缓存删除列表、返回结构一致。 |

API snapshot 对比规则：

- JSON key 必须一致。
- list 顺序必须一致，除非当前接口本来无排序保证；无排序保证的接口也要明确按稳定键排序后比较。
- 金额、数量、价格、FX、收益等字段必须按当前输出精度一致。
- provider 失败时的 `source`、`error`、`price_error`、`fx_error` 不能被静默吞掉。

### 四、计算一致性测试

| 计算能力 | 输入 | 通过标准 |
| --- | --- | --- |
| 股票持仓重建 | `trades.csv` 中 BUY/SELL/RESET 混合流水 | `position_qty`、`avg_cost_local`、`position_cost_local`、`realized_pnl_local`、warnings 完全一致。 |
| 资产同步 | 交易写入后 `_sync_assets_from_trade_positions` | 生成的最新 `valuations` 行完全一致。 |
| 收益曲线 | 相同交易流水、相同 provider 响应 | daily 和 weekly 输出完全一致。 |
| layer 趋势 | `valuations` 历史 | 按 `date + layer` 聚合的 `value_cny` 完全一致。 |
| 当前收益估算 | 相同当前持仓、价格、FX、成本 | `current_value_cny`、`cost_value_cny`、`gain_cny`、`gain_pct` 完全一致。 |
| group 调仓预览 | 相同 group、价格、FX、费用假设 | 当前权重、目标市值、delta、BUY/SELL/HOLD、股数、估算金额完全一致。 |

### 五、provider 与缓存测试

provider 测试要避免依赖实时外部网络作为唯一判断标准。优先使用固定 fake provider 或录制好的 provider response。

| 测试项 | 通过标准 |
| --- | --- |
| `DataRequest` cache key | 同一个请求生成同一个 cache key；allowed providers 顺序变化不影响 key。 |
| 内存 TTL cache | TTL 内命中缓存，TTL 后重新请求。 |
| previous close price | FMP/AkShare/Tushare 成功时，`market_prices` 和 API 输出一致。 |
| FX previous close | 直接汇率和反向推导都能写入 `fx_rates`，API 输出保持当前结构。 |
| provider 失败 | `provider_results` 保存失败原因，API 继续返回当前兼容的 error 字段。 |
| `/api/cache/clear` | 清理内存 cache、价格缓存、FX 缓存，并记录 `cache_operations`。 |
| mock fallback | `cached_prices.csv` 迁移后，mock 价格和 FX 读取结果一致。 |

### 六、双读/双写灰度策略

重构期间建议增加临时开关：

- `ALPHA_LITE_DATA_BACKEND=csv|sqlite`：选择实际读写后端。
- `ALPHA_LITE_COMPARE_BACKENDS=1`：请求时同时读旧 CSV 和新 repository，比较结果并记录差异，但只返回旧结果。
- `ALPHA_LITE_DUAL_WRITE=1`：写操作同时写旧文件和新库，写后读取两边对比。

灰度顺序：

1. 只读对比：所有 GET 接口同时读取旧/新，发现差异就记录 diff。
2. 双写对比：POST/DELETE/PATCH 先保留旧文件为主写，再同步写新库，并比较结果。
3. 新库主读：GET 改为新 repository 返回，旧文件只用于对比。
4. 新库主写：写操作切到新库事务，旧 CSV 变成导出和备份产物。

任何阶段只要发现差异，就回退到旧 CSV/JSON 主路径，直到差异解释清楚。

### 七、调仓新增能力测试

调仓是新增能力，不要求和旧结果一致，但不能破坏旧能力。新增测试重点：

- 保存 `DRAFT`/`PLANNED` 调仓事件不写入 `trades`。
- `rebalance_targets` 保存的是当时快照，后续修改 group 不影响历史事件。
- `rebalance_notes` 支持多条思考记录，按时间稳定排序。
- 执行调仓时，多条 BUY/SELL 要么全部写入 `trades`，要么全部失败回滚。
- 执行后 `rebalance_orders.trade_uid` 能关联到真实交易流水。
- 执行后重新读取 `GET /api/trades/position-summary` 和 `GET /api/assets`，结果与直接手工输入同样交易一致。

### 八、验收标准

- P0 repository 替换完成后，所有现有 API snapshot 与旧实现一致。
- 黄金数据集迁移到 SQLite 后，再导出为兼容 CSV/JSON，与原始黄金数据规范化后一致。
- provider 成功、失败、缓存命中、缓存失效、缓存清理都有测试覆盖。
- undo/redo 在交易写入、删除、资产 RESET 后能恢复到字节级或规范化等价状态。
- 新增调仓功能的保存、回看、执行、取消、复盘都有独立测试。
- 没有通过一致性测试前，不允许把 SQLite 设置为默认后端。

## 需要讨论的问题

- SQLite 是否应该立刻成为默认存储，还是等调仓 UX 稳定后再切换？
- group 调仓是否只基于当前市值，还是要允许加入现金注入/提现假设？
- 执行时是生成可给券商使用的订单，还是只在用户手动输入真实成交后记录？
- 思考记录应该是结构化字段、自由文本，还是两者都支持？
- `BTG` 和 `B2G` 的关系是只在显示层处理，还是正式支持资产代码别名？
- 后续调仓事件是否需要附件，例如券商成交确认、截图或研究笔记？

## 建议的第一个实现切片

1. 增加 `alpha_lite/data/`，先定义 P0 schema：资产层级、资产类型、资产主表、估值、交易、费用策略、group、provider 请求/结果、价格、FX 和缓存条目。
2. 实现 CSV-backed repositories，先包住现有 `assets_config.json`、`valuations.csv`、`trades.csv`、`portfolio_groups.json`、`historical_prices.csv`、`historical_fx.csv` 和 `cached_prices.csv`，保持行为不变。
3. 将 `asset/app/api.py` 和 `asset/domain/analyzer.py` 从直接读写路径，逐步改为调用 repository。
4. 增加 provider cache repository，让 `_provider_cache` 仍负责进程内加速，但本地历史价格/FX 和 provider 原始结果有统一落点。
5. 在 P0 稳定后增加 P1 调仓 schema：`rebalance_events`、`rebalance_notes`、`rebalance_targets`、`rebalance_orders`。
6. 增加 `POST /api/rebalances/preview`、`POST /api/rebalances`、`GET /api/rebalances` 和第一版 `调仓记录` 表格视图。
7. 等一两个真实调仓样例验证事件和订单形状后，再决定 SQLite 默认切换时机。

## 成功标准

- 抽离数据层后，现有资产、交易、收益和 provider 缓存行为不变。
- 新 schema 能覆盖当前所有持久化对象：资产配置、估值、快照、交易、费用策略、group、现金流、历史价格、历史汇率、provider 缓存、撤销栈和操作日志。
- provider 拉取的成功结果、失败原因、原始返回和缓存失效时间都有统一记录位置。
- 用户可以保存一条完整 group 调仓计划，并记录思考，但不必立刻执行交易。
- 用户后续可以打开表格式历史，理解当时为什么调仓。
- 当 SQLite 或等价事务能力可用时，用户可以把已保存调仓作为单个整体执行。
- 即使后续修改 group 成员或目标权重，历史调仓记录也保持稳定。
