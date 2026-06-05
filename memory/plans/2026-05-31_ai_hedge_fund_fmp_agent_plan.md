# AI Hedge Fund 移植与 FMP 美股数据方案

日期：2026-05-31

参考项目：`https://github.com/virattt/ai-hedge-fund`

阅读范围：`src/tools/api.py`、`src/data/models.py`、`v2/data/protocol.py`、`src/main.py`、`src/agents/*`、`app/backend/services/graph.py`、`app/frontend/src/nodes/*` 的相关片段。

## 结论

- 只分析美股时，当前 Alpha Lite 的 FMP 基础可以承接 ai-hedge-fund 的大部分核心财务与价格数据，但第一步不应直接做 agent 编排，而应先盘点 FMP 到底能覆盖哪些接口。
- 已覆盖：美股 quote、历史日线 close、profile、income statement、balance sheet、cash flow、key metrics、analyst estimates、DCF。
- 需要补齐：OHLCV 区间价格、Financial Datasets 风格 financial metrics 映射、动态 line items、market cap、company facts；`company news` 在当前 FMP key 下受订阅限制，`insider trades` 不纳入当前 MVP 范围。
- 扩展层次应尽量收敛在 `providers/`，由 provider 对外暴露统一能力；不要先拆出新的复杂 runtime/data client/cache 体系。
- 数据结果获取后不应只进内存 cache；应像 `provider_price` 一样持久化到当前 runtime storage 对应的 data 文件中，后续优先读本地持久数据。

## 外部项目的数据契约

ai-hedge-fund 的 agent 主要依赖这些函数：

- `get_prices(ticker, start_date, end_date)`：返回日线 OHLCV，字段为 `open/close/high/low/volume/time`。
- `get_financial_metrics(ticker, end_date, period, limit)`：返回估值、盈利、流动性、增长、per-share 等指标，`market_cap` 也常从这里兜底。
- `search_line_items(ticker, line_items, end_date, period, limit)`：按字段名返回动态 line-item 对象。
- `get_market_cap(ticker, end_date)`：今天优先 company facts，否则 financial metrics 最近一期。
- `get_insider_trades(ticker, end_date, start_date, limit)`：用于 sentiment、management quality、contrarian catalyst 等 agent。
- `get_company_news(ticker, end_date, start_date, limit)`：用于 sentiment/news/contrarian agent。
- `get_company_facts(ticker)`：公司元数据、行业、交易所、市值等。

常用 line items：`revenue`, `earnings_per_share`, `net_income`, `operating_income`, `gross_margin`, `operating_margin`, `free_cash_flow`, `capital_expenditure`, `cash_and_equivalents`, `total_debt`, `shareholders_equity`, `outstanding_shares`, `ebit`, `ebitda`, `research_and_development`, `total_assets`, `total_liabilities`, `current_assets`, `current_liabilities`, `depreciation_and_amortization`, `interest_expense`, `issuance_or_purchase_of_equity_shares`, `dividends_and_other_cash_distributions`, `goodwill_and_intangible_assets`。

## FMP 可行性判断

FMP 可作为美股数据源，但需要一层字段适配：

- 价格：现有 `previous_close` 只能取最近收盘，需新增日期区间 OHLCV。
- 财报：现有三表和 key metrics 可映射多数 financial metrics 与 line items。
- 市值：可从 quote/profile/key metrics 派生或按 `price * outstanding_shares` 兜底。
- 新闻：已确认 `api/v3/stock_news` / `press-releases` 在当前 FMP key 下返回 403；若不升级订阅，则不能作为当前 MVP 数据源。
- insider trades：不纳入当前 MVP 范围。

建议 MVP 先开放不依赖 news/insider 的 agent：`valuation`, `fundamentals`, `ben_graham`, `warren_buffett`, `bill_ackman`, `aswath_damodaran`, `cathie_wood`。

依赖 news/insider/完整价格波动的 agent 后置：`sentiment`, `news_sentiment`, `michael_burry`, `peter_lynch`, `phil_fisher`, `charlie_munger`, `nassim_taleb`, `stanley_druckenmiller`, `growth_agent`。

## 第一步先做什么

第一步不是移植 agent，而是做 FMP 接口覆盖检查，输出一张明确的接口盘点表。

检查对象：

- `get_prices`
- `get_financial_metrics`
- `search_line_items`
- `get_market_cap`
- `get_company_news`
- `get_insider_trades`
- `get_company_facts`

对每个接口逐项记录：

- ai-hedge-fund 需要的输入参数。
- ai-hedge-fund 需要的返回字段。
- FMP 当前已有 endpoint/helper 是否已支持。
- 若未支持，属于 direct 可补、derived 可补、还是 unsupported。
- 若可补，新增代码应放在哪个 provider 文件。
- 结果应落到哪个本地 data 文件。

盘点结果建议格式：

| 接口 | 当前状态 | FMP 路径/来源 | 缺口 | 落地文件 |
| --- | --- | --- | --- | --- |
| `get_prices` | partial | historical-price-eod/full | 缺 start-end OHLCV helper | `provider_prices_us.csv` |
| `get_financial_metrics` | partial | key-metrics + quote + profile + statements | 需字段映射 | `provider_financial_metrics_us.jsonl` |
| `search_line_items` | partial | income/balance/cash-flow | 需动态字段选择 | `provider_line_items_us.jsonl` |
| `get_market_cap` | partial | quote/profile/key-metrics | 需 today/history 兜底规则 | `provider_company_facts_us.json` 或 metrics |
| `get_company_news` | unknown | 待实测 | 需探测接口/权限 | `provider_company_news_us.jsonl` |
| `get_insider_trades` | unknown | 待实测 | 需探测接口/权限 | `provider_insider_trades_us.jsonl` |
| `get_company_facts` | partial | profile | 字段不完全一致 | `provider_company_facts_us.json` |

## ai-hedge-fund 模块设计

外部项目当前可抽象成这几层：

- `src/tools/api.py`：统一数据访问函数层。
- `src/data/models.py` / `v2/data/models.py`：数据模型层。
- `src/data/cache.py`：内存缓存层。
- `src/agents/*`：单个 analyst agent 分析层。
- `src/agents/risk_manager.py`：风险控制层。
- `src/agents/portfolio_manager.py`：组合决策层。
- `src/main.py` / `app/backend/services/graph.py`：workflow/graph 编排层。
- `app/frontend/src/*`：独立前端页面与节点式交互层。

这个分层对它自己的项目合理，但直接照搬到 Alpha Lite 会显得过重，尤其会把 provider、storage、agent orchestration 混在一次改造里。

## Alpha Lite 简化模块设计

按你希望的简单方案，建议拆成三块，而不是另起一个复杂 runtime：

### 1. Provider 扩展层

只在 `providers/` 内扩展美股 agent 所需能力：

- `providers/contracts.py`
	- 如有必要再增加 `DataCategory`：`PRICE_BARS`, `FINANCIAL_METRICS`, `LINE_ITEMS`, `COMPANY_NEWS`, `INSIDER_TRADES`, `COMPANY_FACTS`, `MARKET_CAP`。
- `providers/fmp/client.py`
	- 新增原始 endpoint helper。
- `providers/adapters/fmp_adapter.py`
	- 新增标准化输出与字段映射。
- `providers/bootstrap.py`
	- 保持注册逻辑，不新增新体系。

### 2. Storage 持久化层

只在共享 `storage/` 扩展 provider 数据持久化，不做单独 cache 子系统：

- `storage/manager.py`
	- 新增 provider agent 数据文件路径。
	- 新增读写方法。
- `storage/models.py`
	- 如需要，新增 provider data row/model。
- 数据文件建议放在当前 runtime storage 目录下：
	- `provider_prices_us.csv`
	- `provider_financial_metrics_us.jsonl`
	- `provider_line_items_us.jsonl`
	- `provider_company_news_us.jsonl`
	- `provider_insider_trades_us.jsonl`
	- `provider_company_facts_us.json`

读取规则：

- 先读本地持久化 data。
- 本地不存在或数据不满足请求时，再走 FMP。
- FMP 返回成功后，写回本地 data。
- 这里的目标是“本地数据源优先”，不是“请求级内存 cache 优先”。

### 3. Agent 页面与接口层

只新增最薄的一层 API + 页面：

- 后端仍放在 `asset/app/api.py` 或拆到相邻模块，但不要引入大规模 graph runtime。
- 前端新增独立页面 `/agents`。
- 页面负责：输入 ticker、选择 agent、展示结果、保留交流记录。
- agent 本身先按函数集合管理，不急着移植 ai-hedge-fund 的整套 graph/node 系统。

## Provider 与 Storage 任务分开看

### Provider 任务

- 盘点 FMP 对 7 个接口的支持度。
- 补 `client.py` 原始 endpoint helper。
- 补 `fmp_adapter.py` 标准化映射。
- 明确字段 direct/derived/unsupported。

### Storage 任务

- 为每类 provider 数据新增持久化文件。
- 设计唯一键：
	- prices: `symbol + date`
	- financial_metrics: `symbol + report_period + period`
	- line_items: `symbol + report_period + period`
	- news: `symbol + date + title`
	- insider_trades: `symbol + filing_date + name + transaction_date`
	- company_facts: `symbol`
- 实现“本地先读，远端补齐，再落盘”。

### Agent 页面任务

- 增加 `/agents` 页面。
- 增加 `POST /api/agent/run`。
- 增加 agent 对话历史展示。
- 先做结果展示，不把交易执行链路混进来。

## 后端 API 设计

- `GET /api/agent/health`：返回 FMP token 状态、可用 endpoint、已支持 agent 列表。
- `POST /api/agent/probe-data`：输入 ticker，返回数据覆盖情况、缺字段和 FMP 映射状态。
- `POST /api/agent/run`：MVP 同步运行；输入 `tickers`, `start_date`, `end_date`, `selected_agents`, `portfolio`, `model_config`。
- `GET /api/agent/runs/{run_id}`：读取历史运行结果。
- 后续增加 `POST /api/agent/run/stream` 或 SSE，用于推送 agent 进度。

## 新网页设计

新增独立页面：`/agents` 或 `/hedge-fund`，不要塞进现有资产录入首页。

页面区域：

- 顶部：数据源状态卡片，显示 FMP key、数据目录、缓存状态、支持/缺失能力。
- 左侧：ticker 输入、agent 多选、日期区间、初始现金/持仓、模型选择、运行按钮。
- 中间：agent 交流区，用户可以围绕 ticker/组合追问；系统把问题作为 run context。
- 右侧：agent 结果卡，显示 signal、confidence、reasoning、data coverage。
- 底部/抽屉：原始数据覆盖、FMP 字段映射、缺失字段、缓存文件路径。

MVP 交互：单次运行后展示 agent messages；用户继续追问时，将上次 `AgentRunResult` 作为上下文重新调用选定 agent 或 portfolio manager。

## 实施阶段

1. FMP 接口盘点：逐项检查 7 个接口，输出支持矩阵、缺口、落地文件和对应 provider 修改点。
2. Provider 扩展：先补 `get_prices/get_financial_metrics/search_line_items/get_market_cap`，全部在 `providers/fmp/client.py` 与 `providers/adapters/fmp_adapter.py` 内完成。
3. Storage 持久化：在 `storage/manager.py` 增加 provider data 文件与读写逻辑，实现“本地先读、远端补齐、成功落盘”。
4. Agent MVP：移植 2-3 个不依赖 news/insider 的 agent，例如 valuation、fundamentals、ben_graham；先做只读分析输出。
5. 页面 MVP：新增 `/agents` 页面和 `/api/agent/run`；支持 ticker、agent 多选、结果卡、交流记录。
6. 扩展接口：在升级 FMP 订阅或接入替代 provider 之后，再补 news，并开放更依赖事件数据的 agent。
7. 最后才考虑 risk manager、portfolio manager 和更复杂的 graph 化编排。

## 注意事项

- 只做美股时，所有请求必须先 normalize ticker 并拒绝 A 股/港股。
- FMP 字段映射必须显式标注来源：direct、derived、fallback、unsupported。
- Provider 数据持久化是 data source，不是临时 cache；本地文件应可被后续页面和 agent 直接复用。
- Agent 输出是建议，不应直接写入交易流水；如要落地交易，应走现有交易/调仓 preview 与 save 流程。
- 外部项目使用 `FINANCIAL_DATASETS_API_KEY`；本项目继续使用 `FMP_API_KEY`，不要混用环境变量名。