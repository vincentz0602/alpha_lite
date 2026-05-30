# Alpha Lite 数据层与调仓功能重构计划

日期：2026-05-30

状态：MVP 已实现并完成首轮验证：CSV/JSON 落盘、交易备注、资产归档、20 步 undo/redo、非 live provider 缓存、调仓预览/保存/执行、前端调仓页签与回看已接通。

## 当前实现结果

- 已完成 CSV/JSON 持久化路径，新增并接通：`asset_visibility.csv`、`provider_cache.csv`、`rebalance_events.csv`、`rebalance_orders.csv`。
- 已完成股票买卖备注兼容：后端兼容 `note`/`notes`，前端买卖录入和交易流水表都支持显示备注。
- 已完成已清仓股票归档：保留 `trades.csv` 历史盈亏与交易事实，从当前资产视图中隐藏，并支持前端恢复显示。
- 已完成 undo/redo 上限控制：最近 20 步，覆盖交易写入、交易删除、资产归档、调仓保存、调仓执行。
- 已完成 provider 非 live 持久缓存：缓存按顺序写入 `provider_cache.csv`，`live` 数据只走内存/实时返回，不落盘。
- 已完成调仓 MVP 后端：支持 `/api/rebalances/preview`、`/api/rebalances`、`/api/rebalances/{id}`、`/api/rebalances/{id}/execute`。
- 已完成调仓 MVP 前端：单页新增调仓页签，支持预览、保存、查看详情、执行调仓、回看已保存计划。
- 已完成组合配置前端：主页面调仓页可直接新增/删除组合、调整成员与目标权重，并保存到 `portfolio_groups.json`。
- 已完成 debug 数据源模式：支持在前端切换 `live/debug`，切到 debug 后所有资产、交易、调仓、归档、组合配置修改都只写 debug 数据目录，不影响正式数据。
- 已完成首轮自动化测试：`tests/test_asset_api_mvp.py` 覆盖交易备注、资产归档、provider 缓存、调仓执行与 undo/redo。

## Debug 模式设计与实现

### 设计目标

- 提供一个最简单、最安全的“沙盒模式”，用于试录资产、试调仓、试执行交易、试改组合配置。
- 不新增数据库、不引入复杂环境隔离，只基于现有 CSV/JSON 文件目录做双数据源切换。
- 默认正式数据源仍然是 `ONEDRIVE_DIR`；debug 数据源是与其平级的一份 debug 目录副本。

### 目录与切换方式

- `live` 模式：继续使用 `ONEDRIVE_DIR` 作为真实数据根目录。
- `debug` 模式：使用 `ONEDRIVE_DIR` 同级的独立 debug 目录，默认命名为 `原目录名_debug`。
- 当用户第一次切到 debug，或主动点击“重置 Debug 副本”时，系统会把当前正式数据目录中的 CSV/JSON 文件复制一份到 debug 目录。
- 切换模式本质上是运行时切换 `storage_mgr` 指向的数据根目录，并同步清空内存 provider cache、重建 analyzer 和 provider cache 路径。

### 隔离范围

切到 debug 后，下列操作都只影响 debug 数据源：

- 资产录入、资产修改、资产删除/归档/恢复。
- 股票买卖记录新增、删除、undo、redo。
- 调仓预览后保存计划、查看计划、执行调仓。
- 组合配置的新增、删除、成员调整、目标权重保存。
- 非 live provider 持久缓存文件写入。

下列行为不属于“写真实数据”的范围，但仍会跟随当前模式读取对应目录中的数据：

- 当前资产读取。
- 交易流水回看。
- 调仓计划列表和详情查看。
- 当前收益页、收益曲线页的估值与回看。

### MVP 边界

- debug 模式不是多用户、多会话隔离，只是当前服务进程中的运行时数据源切换。
- 当前实现不做“每个浏览器标签页独立模式”；切换后整个后端进程都会使用当前模式。
- `live` 实时行情本身不落盘，仍按当前 provider 调用返回；但由此触发的非 live 缓存写入会进入当前模式对应的数据目录。
- 若需要重新让 debug 与正式数据保持一致，应主动执行“重置 Debug 副本”，而不是假定它会自动同步。

### 使用建议

1. 先在 `live` 下确认当前正式数据完整。
2. 切到 `debug`，必要时先重置 debug 副本。
3. 在 debug 中尝试组合配置调整、买卖录入、调仓保存与执行。
4. 验证结果后切回 `live`，正式数据不会包含 debug 期间的改动。

## 目标与原则

- 数据全部存放于 CSV/JSON 文件，位置与当前一致（如 `ONEDRIVE_DIR` 下的 `valuations.csv`、`trades.csv`、`portfolio_groups.json` 等）。
- 不引入 SQLite 或其他数据库，后端实现全部基于 pandas/文件操作。
- 先抽象 repository 层，所有读写都通过 repository，便于后续切换存储方案。
- 现有股票买卖本身就是一等记录对象，必须继续完整保存、查询和回看，不能因为引入调仓而弱化原有 `BUY`/`SELL` 流程。
- 只实现调仓最小闭环：group 配置、调仓计划保存、调仓建议生成、调仓执行写入交易流水。
- 股票买卖和调仓都支持 `note`/备注字段，用于记录相关信息，默认空字符串。
- 支持基础 undo/redo，最多保留最近 20 步操作，优先覆盖交易写入、交易删除和调仓执行。
- provider 拉取结果需要按“请求顺序 + 数据类型”落地缓存；`live` 类实时数据不进入本地缓存。
- 现有资产、交易、收益、provider 缓存等功能全部保持不变。
- 只要 CSV 能满足需求，优先保证可维护性和可手工检查。

## MVP 范围

1. **数据层抽象**：
   - 创建 `alpha_lite/data/`，实现基于 CSV/JSON 的 repository。
   - 只支持当前已有的文件结构和字段。
   - 资产、交易、group、provider 缓存等全部按原有文件名和格式存放。
   - 保留 `trades.csv` 作为股票买卖主记录文件；新增字段时优先兼容现有结构，例如为交易补充 `note` 列。
   - 调仓数据单独存放，例如 `rebalance_events.csv`、`rebalance_orders.csv`；两者同样带 `note` 字段，默认空。
2. **API 层适配**：
   - `asset/app/api.py`、`asset/domain/analyzer.py` 只通过 repository 读写数据。
   - 不再直接操作文件路径。
   - 现有股票 `BUY`/`SELL` 接口保持行为不变，但统一走 repository，并保留备注读写能力。
3. **调仓功能 MVP**：
   - 支持 group 配置、调仓建议生成、调仓计划保存、调仓计划执行（写入交易流水）。
   - 调仓计划保存为 CSV/JSON 文件（如 `rebalance_events.csv`、`rebalance_orders.csv`）。
   - 调仓计划和调仓执行都支持备注字段，默认空字符串。
   - 不实现事务和复杂快照，但要提供可用的 undo/redo，最多保留最近 20 步。
4. **测试与验收**：
   - 所有现有 API、页面、计算结果与重构前完全一致。
   - 新增调仓相关接口和表格视图，能保存/回看/执行一次调仓。
   - 交易和调仓的备注字段能正确保存、读取、为空时兼容旧数据。
   - undo/redo 在最近 20 步范围内可用，超过 20 步后按 FIFO 丢弃最旧记录。
   - provider 非 live 拉取结果能按顺序和类型缓存；live 数据不写入本地缓存。

## 关键数据约束

- `trades.csv` 继续作为股票买卖事实表，`BUY`、`SELL` 记录必须可回看、可筛选、可参与持仓重建。
- 交易备注字段命名统一为 `note`，默认值为空字符串，旧数据缺列时读取时补空。
- 调仓事件和调仓订单也统一使用 `note` 字段，默认值为空字符串。
- undo/redo 采用简单栈模型即可，可继续使用 JSON 文件保存，例如 `trade_undo_stack.json`、`trade_redo_stack.json`，总长度各不超过 20。
- provider 缓存至少记录：请求时间顺序、数据类型、关键请求参数、返回结果、来源 provider。
- `live`/实时行情只走内存或直接返回，不落本地 CSV/JSON 缓存，避免脏缓存影响判断。

## CSV 字段设计与关系

### 1. `trades.csv`

用途：股票买卖事实表，也是持仓重建和调仓执行后的最终落点。

建议字段：

- `uid`：交易唯一标识。
- `trade_date`：交易日期。
- `asset_code`：资产代码。
- `asset_name`：资产名称。
- `market`：市场，如 `US`、`HK`、`CN`。
- `currency`：交易币种。
- `side`：`BUY`、`SELL`，保留兼容 `RESET` 的空间。
- `quantity`：成交数量。
- `price`：成交价格。
- `fee`：费用，默认 `0`。
- `tax`：税费，默认 `0`。
- `fx_rate`：折算汇率。
- `gross_amount`：成交原币金额，不含费用税费。
- `net_amount`：成交原币净额，含费用税费。
- `gross_amount_cny`：折算后成交金额。
- `net_amount_cny`：折算后净额。
- `source_type`：来源，例如 `manual_trade`、`rebalance_execution`。
- `source_id`：来源对象 ID；若来自调仓，则对应 `rebalance_events.csv.rebalance_id`。
- `note`：备注，默认空字符串。
- `created_at`：创建时间。
- `updated_at`：更新时间。

### 2. `rebalance_events.csv`

用途：保存一次调仓计划本身，不直接等同于交易流水。

建议字段：

- `rebalance_id`：调仓事件唯一标识。
- `group_id`：group 标识。
- `group_name`：group 名称快照。
- `rebalance_date`：调仓日期。
- `status`：`DRAFT`、`PLANNED`、`EXECUTED`、`CANCELLED`。
- `base_currency`：本次调仓统一计算币种，MVP 可固定为 `CNY`。
- `total_value`：调仓时 group 总市值。
- `cash_delta`：额外投入或回收现金，默认 `0`。
- `reason`：本次调仓原因，默认空字符串。
- `note`：备注，默认空字符串。
- `executed_at`：执行时间，未执行为空。
- `created_at`：创建时间。
- `updated_at`：更新时间。

### 3. `rebalance_orders.csv`

用途：保存某次调仓下每个资产的建议动作或执行结果。

建议字段：

- `order_id`：调仓订单唯一标识。
- `rebalance_id`：所属调仓事件，关联 `rebalance_events.csv.rebalance_id`。
- `asset_code`：资产代码。
- `asset_name`：资产名称快照。
- `current_quantity`：当前持仓数量。
- `current_price`：调仓时价格。
- `fx_rate`：调仓时汇率。
- `current_weight`：当前权重。
- `target_weight`：目标权重。
- `target_value`：目标市值。
- `delta_value`：需要调整的金额。
- `side`：`BUY`、`SELL`、`HOLD`。
- `suggested_quantity`：建议调整数量。
- `executed_quantity`：实际执行数量，未执行为空。
- `executed_price`：实际执行价格，未执行为空。
- `trade_uid`：若已执行，关联 `trades.csv.uid`；一条 order 对应一条 trade。
- `status`：`PLANNED`、`EXECUTED`、`SKIPPED`、`FAILED`。
- `note`：备注，默认空字符串。
- `created_at`：创建时间。
- `updated_at`：更新时间。

### 4. `provider_cache.csv`

用途：缓存非 `live` 的 provider 拉取结果，便于复用和回溯。

建议字段：

- `cache_id`：缓存记录唯一标识。
- `request_seq`：请求顺序号，按追加顺序递增。
- `data_type`：数据类型，例如 `previous_close`、`historical_price`、`fx`、`profile`。
- `symbol`：请求标的。
- `market`：市场。
- `provider_id`：provider 来源。
- `request_key`：规范化请求键，用于命中缓存。
- `request_params_json`：请求参数 JSON。
- `response_json`：返回结果 JSON。
- `requested_at`：请求时间。
- `expires_at`：过期时间；无过期可为空。
- `note`：可选备注，默认空字符串。

规则：

- 仅缓存非 `live` 数据。
- 按 `request_seq` 保持顺序追加，便于回看和调试。
- 命中缓存时按 `request_key + data_type` 查找最近一条未过期记录。

### 5. `trade_undo_stack.json` 与 `trade_redo_stack.json`

用途：保存最近 20 步可撤销/可重做操作。

建议字段：

- `op_id`：操作唯一标识。
- `op_type`：操作类型，例如 `trade_create`、`trade_delete`、`rebalance_execute`。
- `target_type`：对象类型，例如 `trade`、`rebalance`。
- `target_id`：对象 ID，例如 `uid` 或 `rebalance_id`。
- `before_state`：操作前快照。
- `after_state`：操作后快照。
- `created_at`：记录时间。

规则：

- 两个栈最大长度都为 20。
- 新操作写入 undo 栈时，redo 栈清空。
- 调仓执行应作为单个整体操作写入，避免撤销时只回滚部分订单。

## 关键关系

- `rebalance_events.csv.rebalance_id` 是调仓主键，`rebalance_orders.csv.rebalance_id` 外键式关联到它。
- `rebalance_orders.csv.trade_uid` 关联 `trades.csv.uid`，表示某条调仓订单最终生成的真实交易。
- `trades.csv.source_type='rebalance_execution'` 时，`trades.csv.source_id` 对应 `rebalance_events.csv.rebalance_id`。
- 一个 `rebalance_event` 对应多条 `rebalance_orders`，一条 `rebalance_order` 在 MVP 中最多对应一条 `trade`。
- undo/redo 针对的是“操作”而不是单文件；一次调仓执行虽然会写多条 `trades.csv`，但在撤销栈中应视为一步。
- `provider_cache.csv` 与交易、调仓没有强外键，只作为价格、汇率和其他 provider 数据的缓存来源。

## 资产与调仓的联动方式

MVP 下，资产和调仓不是两套独立数据，而是一条串起来的链路：资产现状提供调仓输入，调仓执行再反向改变资产现状。

### 1. 调仓输入来自现有资产和 group 配置

- 当前资产现状主要来自 `valuations.csv` 和 `trades.csv`。
- `valuations.csv` 提供当前资产数量、市值、币种、价格等“当前快照”。
- `trades.csv` 提供股票买卖事实，用于在需要时重建股票真实持仓、平均成本和历史交易背景。
- `portfolio_groups.json` 提供 group 成员和目标权重。
- 调仓预览时，系统先读取某个 group 下的资产列表，再结合当前资产市值、最新价格、汇率，计算每个资产当前权重与目标权重之间的差值。

### 2. 调仓计划是对资产状态的“快照化表达”

- `rebalance_events.csv` 保存一次调仓计划本身，例如针对哪个 group、调仓日期、总市值、原因和备注。
- `rebalance_orders.csv` 保存这次调仓里每个资产的建议动作。
- 这里的每一行 order 本质上都是“基于当前资产状态算出来的调整建议”，例如某个资产需要 `BUY` 多少、`SELL` 多少，或者 `HOLD`。
- 因此，调仓并不自己维护一套独立持仓；它引用的是生成计划当时的资产快照和 group 配置结果。

### 3. 调仓执行通过交易流水回写资产

- 调仓计划保存时，不直接改资产，不直接改 `trades.csv`。
- 只有用户执行调仓时，系统才把 `rebalance_orders.csv` 中状态为可执行的 `BUY`/`SELL` 行逐条转换成 `trades.csv` 记录。
- 这些交易行通过 `source_type='rebalance_execution'` 和 `source_id=rebalance_id` 回链到对应调仓事件。
- 生成交易后，再沿用现有股票交易的同步逻辑，更新资产当前状态；也就是资产变化不是由调仓表直接写出来，而是由交易流水驱动。

### 4. 资产是“结果”，调仓是“决策过程”

- `valuations.csv` 和当前持仓代表执行后的资产结果。
- `rebalance_events.csv` 和 `rebalance_orders.csv` 代表执行前的计划、推演和执行记录。
- 两者职责不同：
   - 资产表回答“现在持有什么、值多少钱”。
   - 调仓表回答“为什么调、打算怎么调、最后是否执行”。
- 这样可以避免把“当前资产状态”和“历史调仓决策”混在同一张表里，后续回看也更清晰。

### 5. undo/redo 也按这条联动链路工作

- 普通手工股票买卖：撤销的是 `trades.csv` 的新增或删除，然后再回算资产状态。
- 调仓执行：撤销的不是单独某一条 order，而是这次调仓执行生成的整组交易。
- 撤销后，相关 trade 被回滚，资产状态随之恢复；调仓事件状态也应同步回到执行前状态，例如从 `EXECUTED` 回到 `PLANNED`。

### 6. MVP 的核心联动原则

- 调仓读取资产，不直接拥有资产。
- 调仓执行生成交易，交易再驱动资产变化。
- 资产与调仓之间的主连接键是 `asset_code` 和 `rebalance_id`。
- 股票买卖和调仓执行最终都收敛到 `trades.csv`，这样持仓重建、收益计算和资产同步仍然只需要围绕一套交易事实表展开。

## 已清仓但保留盈亏的支持方式

如果一个股票已经买卖完成，你希望“当前资产里不再显示它”，但又要“保留它的历史盈亏和交易记录”，MVP 应按“隐藏当前持仓，不删除历史事实”的方式支持。

### 设计原则

- 不删除 `trades.csv` 中的历史 `BUY`/`SELL` 记录。
- 已实现盈亏、历史收益、交易回看，统一继续基于 `trades.csv` 计算。
- 当前资产列表只展示“当前仍持有”或“明确标记为显示”的资产。
- 一个股票从当前资产中移除，不等于删除这个股票的历史存在。

### 推荐实现

1. 当某股票持仓数量已经变为 `0` 时，允许用户将它从当前资产列表中隐藏或归档。
2. 隐藏/归档动作只影响当前资产展示，不影响 `trades.csv` 中的历史流水。
3. `GET /api/assets` 默认过滤掉“已清仓且已隐藏”的资产。
4. `GET /api/trades`、持仓历史、已实现盈亏统计仍然保留该股票的数据。
5. 如果未来再次买入同一个 `asset_code`，则自动恢复到当前资产视图中，无需丢失旧历史。

### MVP 数据落地建议

为避免改动过大，MVP 不新增复杂主表，优先采用以下两种简单方式之一：

- 方式 A：在 `valuations.csv` 中增加 `asset_status` 字段，取值如 `ACTIVE`、`HIDDEN`、`ARCHIVED`。
- 方式 B：新增一个轻量文件，例如 `asset_visibility.csv`，只保存 `asset_code` 和显示状态。

MVP 更推荐方式 B，因为它不会污染现有估值数据语义：

- `asset_visibility.csv` 建议字段：
   - `asset_code`：资产代码。
   - `visibility`：`VISIBLE`、`HIDDEN`、`ARCHIVED`。
   - `reason`：原因，默认空字符串。
   - `updated_at`：更新时间。

### 与盈亏计算的关系

- 已实现盈亏继续由 `trades.csv` 的买卖流水计算，不依赖当前是否在资产列表显示。
- 未实现盈亏只对当前仍持有数量大于 `0` 的资产计算。
- 当某股票全部卖出后：
   - 它的未实现盈亏自然归零。
   - 它的已实现盈亏保留在历史统计中。
   - 如果用户选择隐藏，它将不再出现在当前资产列表。

### 与删除操作的区别

- “删除当前资产”在 MVP 中应解释为“从当前资产视图移除”或“归档”，而不是物理删除。
- 只有错误录入场景，才允许真正撤销交易或通过 undo/redo 回滚。
- 对于已经真实发生过的买卖，不应因为想隐藏当前资产而删除 `trades.csv` 里的记录，否则历史盈亏会丢失。

## 建议落地方式

1. 先把现有股票买卖接口全部切到 repository，并在 `trades.csv` 上补齐 `note` 兼容逻辑。
2. 再实现调仓 `rebalance_events.csv` 和 `rebalance_orders.csv`，字段尽量少，只保留预览/保存/执行所需列。
3. 用简单的 JSON 栈实现 undo/redo，每次交易新增、删除、调仓执行都写入一条操作快照，超过 20 条就裁剪。
4. 为 provider 增加一个顺序追加式缓存文件，按请求类型分层存放或在同一文件中加 `data_type` 字段；`live` 请求直接跳过落盘。

## 后续可选项（非 MVP 范围）

- SQLite 后端、事务、schema migration、复杂快照、超过 20 步的历史回放、复杂缓存淘汰策略等。
- 只在 CSV 方案遇到性能/一致性/维护瓶颈时再评估。

---

本计划为最小可用产品（MVP）路线，优先保证功能落地和可维护性，后续如需扩展再行讨论。
