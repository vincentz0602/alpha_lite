# Provider 重构计划

日期：2026-05-31

范围：`alpha_lite/providers/**` 以及上层 `asset/app/api.py` 中对 provider 的调用方式。

目标：
1. 提供单一价格入口，上层只需传入资产代码，由 provider 自行决定路由（FMP/AkShare/Tushare）与价格口径（live/previous_close）。
2. 真正复用 `historical_prices.csv` 中的历史收盘价与 live 采样结果，避免每次页面切换重新拉取。
3. 修复在 debug/切换数据源、多 Tab 切换、网络波动场景下的 provider 失败与静默回退。

---

## 一、Debug 环境下复现的失败与原因

在 `c:\Users\71551\code\alpha_lite` 下使用 `asset\.venv\Scripts\python.exe -m providers.probe` 进行实测，复现到下列问题：

### 1. A 股价格静默回退到 mock（高优先级）
- 现象：`probe --category PRICE --symbol 300750 --market CN_A` 返回 `ok=True source=mock data=9.2`；`600519` 也回退到 `report` 而非 `tushare`。
- 根因：`asset/.venv` 未安装 `tushare`，[providers/bootstrap.py](alpha_lite/providers/bootstrap.py) 的 `try/except` 仅 `print` 一行 warning 即跳过注册：
  ```
  Warning: Tushare provider skipped: No module named 'tushare'
  ```
  之后 [providers/registry.py](alpha_lite/providers/registry.py) 的 `fetch` 顺序匹配 `report → mock`，最终命中 mock 的 `9.2` 兜底价；上层未拿到任何错误，导致 A 股资产估值长期不真实。
- 同类风险：AkShare 任一依赖（如 `pandas`/`requests`）异常时同样静默退化。

### 2. 上层切换/操作导致价格状态被反复清空（高优先级）
- 现象：每次切换 `live/debug`、保存资产、调仓执行后，US/HK/A 价格全部重新走网络。
- 根因：[asset/app/api.py](alpha_lite/asset/app/api.py) 把 provider 价格缓存放在模块级 `dict _provider_cache`（TTL 300s），并在 API 层读写 `provider_cache.csv`；在 `_set_active_data_mode`、`update_assets`、`clear_cache` 等多处直接 `_provider_cache.clear()` + `_sync_provider_registry()`（line 186 / 234 / 311）。这些逻辑没有进入 provider/router 层，且 `historical_prices.csv` 没有作为价格查询主表使用，导致页面切换和数据源切换仍会重复触发远程请求。

### 3. 切换数据源时 provider 注册表存在竞态（中优先级）
- 现象：debug 与 live 之间快速切换、或保存资产时刚好有未完成的并发 price 请求，偶发 `KeyError`/空结果/`provider returned empty price`。
- 根因：`_sync_provider_registry` 在请求处理过程中清空并重建 `registry._providers` 等字典，而 `_fetch_market_price_requests` 使用 `ThreadPoolExecutor` 并把 `registry.fetch` 提交到后台线程，两者无锁；`FMPClient`/`TushareProvider`/`AkShareProvider` 单例也会被替换，正在持有旧实例的线程拿到的可能是已失效的连接/客户端。

### 4. 提供者本身不知道“当前应该取哪种价格”
- 现象：US 同一代码可能要 live 或 previous_close；HK/A 只有日线；调用方需要在 `params={"price_kind": ...}` 与 `allowed_provider_ids` 之间做大量分支（见 `_fetch_us_return_prices`、`_fetch_market_price_requests`、`US_CLOSE_PRICE_SOURCES` 等常量）。
- 根因：`PRICE` 类别下，决策（市场/口径/provider 选择）全部下放到了 `asset/app/api.py`，provider 抽象层只是一个透传 + 简单 fallback 列表。

### 5. AkShare 全历史拉取，HK 路径偶发超时
- 现象：在网络抖动时 `0700.HK`、`09988.HK` 会偶发返回 `ok=False`。
- 根因：[providers/akshare/client.py](alpha_lite/providers/akshare/client.py) 调用 `stock_hk_daily` 不传日期范围，每次都拉全历史（几十年 K 线），耗时高、易失败；失败后没有 fallback 到 FMP/Tushare。

### 6. 每次 fetch 都重新发起远程请求
- 现象：同一日内多次刷新页面，FMP/Tushare 调用计数线性增长；遇到限流或熔断后 provider 仍然反复重试同一请求。
- 根因：`registry.fetch` 内部不读取 `historical_prices.csv`；现有 `provider_cache.csv` 读写也位于 `asset/app/api.py`，没有成为 provider/router 的统一价格状态。

### 7. 失败信息粒度过细，难以定位
- `_fetch_market_price_requests` 出错时只在 result 里写 `"provider price unavailable"`；上层只看到 `price_error`，没有 provider 链路（试了哪些 provider、各失败原因），不利于在 UI/日志中诊断。

---

## 二、重构后的统一价格入口

### 2.1 新 API（保持 `DataRequest`/`ProviderResult` 形态不变）

在 `providers/registry.py`（或新增 `providers/price.py`）增加一个用户友好的入口。该入口仍允许调用方显式指定 `live` 或最近收盘价；默认 `mode="auto"` 时由 provider/router 根据市场、交易时段、采样粒度自行选择。这对应股票收益页的“手动更新”能力：默认展示 provider 判断后的价格，用户主动刷新/手动更新时可以要求 live。

```python
def get_latest_price(
    symbol: str,
    *,
    market: Optional[Market] = None,
    asset_type: Optional[AssetType] = None,
    as_of: Optional[date] = None,
    mode: Literal["auto", "live", "close"] = "auto",
    allow_stale_days: int = 7,
    currency_hint: Optional[str] = None,
) -> ProviderResult: ...
```

参数说明：
- `symbol`：资产代码，必填。允许传项目内代码格式，例如 `PDD`、`SGOV`、`0700.HK`、`600519`。
- `market`：可选市场。若调用方已知市场应显式传入；未传时由 symbol 规则推断。
- `asset_type`：可选资产类型。用于区分 equity/ETF/fund/cash；未传时由 symbol 与 market 推断。
- `as_of`：查询日期。`mode="close"` 时表示需要该日期之前最近一个交易日收盘价；未传默认今天。
- `mode`：价格口径。`"auto"` 为默认，由 provider/router 决定；`"live"` 表示调用方明确要求实时/近实时价格；`"close"` 表示调用方明确要求最近收盘价。
- `allow_stale_days`：当指定日期没有最新收盘数据、且远程 provider 失败时，允许使用多少天内的 historical 旧收盘价作为带 warning 的结果。`mode="live"` 且调用方明确要求 live 时不使用 stale close 伪装成 live。
- `currency_hint`：可选币种提示，用于写入 `raw` 和后续 FX/估值链路，不参与 provider 凭证或路由选择。

调用方通常只传 `symbol`（必要时给 `market`），其它由 provider 层决定。返回 `ProviderResult`，`data` 为浮点价格，`raw` 含 `provider_id / price_kind / as_of / source_chain / from_historical / sampled_at / stale` 等可观测字段。

上层批量调用使用：

```python
def get_latest_prices(items: Sequence[PriceQuery]) -> Dict[str, ProviderResult]: ...
```

去除 `asset/app/api.py` 中的 `US_CLOSE_PRICE_SOURCES`/`CN_A_CLOSE_PRICE_SOURCES`/`HK_CLOSE_PRICE_SOURCES`、`price_kind` 分支、`_fetch_us_price_requests` 与 `_fetch_market_price_requests` 中的 provider 选择逻辑。

### 2.2 路由表（单市场单主 provider）

| 输入 | provider | 默认口径 | 说明 |
| --- | --- | --- | --- |
| `Market.US`（含 ETF、SGOV） | `fmp` | `mode=auto`：交易时段按 10 分钟采样 live，否则 close | 不走其它 provider 兜底；debug/mock 只用于显式 debug 场景。 |
| `Market.HK` | `akshare` | close | 港股本轮只取日线最近收盘价，不接 FMP 兜底。 |
| `Market.CN_A` | `tushare` | close | A 股本轮只取 Tushare 日线最近收盘价，不接 AkShare 兜底。 |
| `Market.MANUAL` / `Market.UNKNOWN` | `report` | close/manual | 手工录入价或报告价；推断失败时要求显式 `market`。 |

`symbol` 推断市场规则（无 `market` 参数时使用）：
- 6 位纯数字、`6` 开头 → `CN_A`（SH）；`0/3` 开头 → `CN_A`（SZ）。
- 以 `.HK` 结尾或 4–5 位数字 + 港股前缀 → `HK`。
- 其余字母代码 → `US`。
- 推断失败返回 `ProviderResult.failure` 并要求显式 `market`。

### 2.3 价格口径决策（`mode=auto`）

伪代码：
```
if mode == "live": kind = "live"
elif mode == "close": kind = "close"
elif market == US and is_us_market_open(now): kind = "live_sampled"
elif market in {HK, CN_A}: kind = "close"
else: kind = "close"
```
live 采样规则：
- `mode="auto"` 且美股开盘时，不再使用 60s TTL；改为按 10 分钟为一个采样节点。例如 10:03、10:08 都落在同一个 10 分钟窗口内，直接使用该窗口已经写入 `historical_prices.csv` 的 live 采样结果。
- 每个采样节点最多发起一次 live 请求；成功后写入 `historical_prices.csv`，`price_kind="live"`，`sampled_at` 为实际获取时间，`sample_bucket` 为 10 分钟窗口。
- 如果采样窗口内已经有 live 结果，`mode="auto"` 直接返回 historical 中的采样结果，不再重复请求。
- 只有调用方显式传 `mode="live"` 时，才绕过 10 分钟采样窗口，强制重新请求 live，并用最新结果覆盖/追加该采样节点记录。
- 若 `mode="live"` 但 provider 不支持 live（HK/A），自动降级为 `close` 并在 `raw.downgrade_reason` 标注。

### 2.4 Storage 管控的 Historical 数据

本轮把“去掉 provider cache”作为明确迁移内容：不再新增 `providers/cache.py`，也不再把 `provider_cache.csv` 作为价格缓存主路径。provider 层只负责拉取和标准化，数据持久化由 storage/data layer 管控。

设计原则：
- `StorageManager` 或其下沉出的 data store 负责所有 historical provider 数据的文件路径、读写、去重、补齐进度和重建动作。
- provider/router 不直接拥有缓存文件，只通过 storage 注入的 store 接口读写 historical 数据。
- 当前第一张表叫 `historical_prices.csv`，用于存储持有标的的 close 与 live 采样结果；后续可以扩展到其它 provider historical 数据，例如基本面/财务/指标等历史表，仍由 storage 层统一管理。
- `provider_cache.csv` 的价格读写路径要从 `asset/app/api.py` 和 provider 新入口中移除；若保留该文件，只作为旧数据迁移输入或非 PRICE 诊断日志，不作为价格查询来源。

`historical_prices.csv` 表契约：
- `historical_prices.csv` 是价格查询的唯一持久价格表，覆盖 close 与 live 采样结果。
- 建议字段：`symbol`、`market`、`trade_date`、`price_kind`、`price`、`source`、`provider_id`、`sample_bucket`、`sampled_at`、`raw_json`、`warnings_json`、`updated_at`。
- close 数据主键：`(symbol, market, trade_date, price_kind="close")`。
- live 采样数据主键：`(symbol, market, trade_date, price_kind="live", sample_bucket)`。
- 网络成功后只写入 `historical_prices.csv`；不再维护 `_provider_cache` 或 `provider_cache.csv` 的价格读写路径。

首次启动/数据源初始化时构建 historical：
1. 从当前持仓、交易流水和估值记录中收集股票资产。
2. 对每个资产计算最早持有日期：优先使用第一笔 BUY 交易日期；没有交易流水时使用估值/资产记录中最早 `record_date`；仍没有则使用当前日期。
3. 按 `symbol + market` 路由到唯一 provider：美股 FMP、港股 AkShare、A 股 Tushare。
4. 从最早持有日期到今天拉取每日 close，写入 `historical_prices.csv`。
5. 后续启动只补齐缺失日期，不重复拉取已存在的 close 记录。

首次启动/补齐进度：
- 补齐前先计算任务总量：所有 `symbol + market + trade_date` 中缺失 close 的记录数。
- 补齐过程中维护进度状态：`total_items`、`completed_items`、`failed_items`、`current_symbol`、`current_market`、`started_at`、`updated_at`、`percent`。
- `percent = completed_items / total_items * 100`；`total_items=0` 时直接标记完成。
- API 暴露进度查询，例如 `/api/provider/historical-progress` 或并入 runtime payload，前端首次启动/手动重建时展示拉取百分比。
- 单个 symbol 拉取失败不阻塞其它任务；失败记录写入进度和 warnings，后续启动继续补缺口。

查询命中策略：
1. `mode="close"`：只查 `historical_prices.csv` 的最近 close；若缺失则触发 provider 拉取并补写历史 close。
2. `mode="auto"`：美股开盘时优先查当前 10 分钟 live 采样节点；未命中才请求 live 并写入 historical。非开盘或 HK/A 直接查 close。
3. `mode="live"`：强制请求 live；成功后写入当前 10 分钟采样节点。失败时返回失败，不把 close 结果伪装成 live。
4. provider 失败时，若 `allow_stale_days` 内存在 close 记录，可返回带 `warnings=["stale"]` 的成功结果；显式 `mode="live"` 除外。
5. 当前资产/收益 API 的展示优先级：除非调用方指定实时价格且实时请求成功，否则都使用 close；一旦某个 10 分钟采样节点已有成功 live 结果，后续刷新/切换/重新计算不能用 close 覆盖该 live 结果，只能返回该 live 采样或由显式 `mode="live"` 获取更新 live。

### 2.5 线程与生命周期

- `FMPClient` / `TushareProvider` / `AkShareProvider` 改为模块级懒加载单例，并在 `ProviderRegistry` 上加 `RLock` 守护 `_providers` 字典；`_sync_provider_registry` 用同一把锁包住替换。
- ThreadPool 使用每次请求独立的 executor；同一批次内对相同 `symbol + market + mode + sample_bucket` 去重，避免重复请求。
- 不再在数据源切换时清空 provider 实例，只切换 storage 路径；historical 表随当前 storage manager 读取。

### 2.6 适配器职责收敛与假设检验

假设：如果首次启动/补齐流程已经成功构建 `historical_prices.csv`，正常查询 close 时就不应该再触发 provider，也不应该在适配器层发生失败。

结论：该假设在“close 查询路径”上成立，但只成立于两个前提：
1. `historical_prices.csv` 已经覆盖请求日期之前的最近交易日 close。
2. 查询入口严格先读 storage 层 historical，只有缺口补齐/手动重建/live 强制刷新才调用 provider。

因此 2.6 不需要设计复杂的 adapter fallback 链。适配器只保留三类职责：
- 批量补齐 historical 缺口时，按日期窗口拉取 close 数据。
- 显式 `mode="live"` 或 `mode="auto"` 当前采样节点缺失时，拉取 live 数据。
- 将 provider 原始错误标准化为结构化错误，供补齐进度和诊断展示。

具体收敛：
- `FMPAdapter.fetch`：保留现有分类分支；`PRICE` 分支接收 `params.price_kind in {"live","close"}`，与新入口一一对应。close 的日常读取不经 adapter，只在 historical 缺口补齐时调用。
- `AkShareProvider.get_hk_daily_close`：只做 HK close 补齐，支持日期范围/窗口，去掉每次拉全历史；不做 FMP 兜底。
- `TushareProvider`：只做 A 股 close 补齐，失败时返回结构化 `error_code`（rate_limit / no_data / auth）。
- 所有 adapter 失败只影响“补齐任务”或“显式 live 请求”，不影响已经存在的 historical close 读取。

### 2.7 失败可观测性

- `ProviderResult.raw` 统一含：
  - `provider_id`、`source_chain`（如 `["tushare(ok)"]` 或 `["fmp(http_429)"]`）
  - `price_kind`、`as_of`、`from_historical`、`sample_bucket`、`sampled_at`、`stale`
- `registry.get_latest_price` 在所有 provider 都失败时返回 `ok=False`，`error` 为聚合摘要，`warnings` 列出每个 provider 的错误码，方便前端展示 “FMP HTTP 429 / AkShare timeout” 等具体原因。

---

## 三、上层（`asset/app/api.py`）的对应改动

1. 删除 `US_CLOSE_PRICE_SOURCES`、`CN_A_CLOSE_PRICE_SOURCES`、`HK_CLOSE_PRICE_SOURCES`、`FX_CLOSE_SOURCES`、`PROVIDER_CACHE_TTL_SECONDS`、`LIVE_PRICE_CACHE_TTL_SECONDS`、`_provider_cache`、`_provider_cache_key`、`_get_provider_cache`、`_set_provider_cache`、`_fetch_us_price_requests`、`_fetch_market_price_requests`、`_fetch_us_return_prices`、`_fetch_ah_return_prices`、`_tag_price_result`、`_provider_price_symbol`、`_price_source_label`。
2. 在 valuation/return 计算路径中改成：
   ```python
   queries = [PriceQuery(symbol=a["asset_code"], market=normalize_market(a["market"])) for a in stock_assets]
   price_map = registry.get_latest_prices(queries, mode="auto" if live else "close")
   ```
3. `clear_cache` API 不再删除 `historical_prices.csv`。如果仍保留接口，应改成“重建 historical”或“清除 live 采样节点”的显式动作，避免误删长期收盘历史。
4. `_set_active_data_mode` 不再 `_sync_provider_registry`（去掉重建 provider），只切换 `storage_mgr`，并让 provider/router 使用当前 storage manager 对应的 `historical_prices.csv`。
5. `price_kind`、`price_source` 等响应字段从 `ProviderResult.raw` 取值，不再在 api.py 内拼接。
6. 当前资产接口默认返回 close；只有请求显式要求实时价格且 live 成功时才返回 live。若本轮交互中已经有成功 live 采样，刷新/切换/重新计算不能用 close 覆盖该结果；响应应继续标注 `price_kind="live"`、`sample_bucket` 和 `sampled_at`。

---

## 四、迁移与验收

### 4.1 拆分 PR
1. **依赖与环境修复**：在 `asset/.venv` 安装缺失的 `tushare`、`akshare`；`bootstrap.py` 对缺失依赖从静默 `print` 改为返回 `ProviderHealth(ERROR)` 并在 `/api/runtime-mode`、`/api/cache/clear` 响应中暴露 health。
2. **移除 PRICE provider cache 路径**：冻结并迁移 `asset/app/api.py` 中 `_provider_cache` / `provider_cache.csv` 的 PRICE 读写；PRICE 新路径只读写 storage 层 historical store。
3. **`get_latest_price` 入口与 historical 表**：实现 symbol→market 推断、mode 参数、10 分钟 live 采样节点、`historical_prices.csv` 读写；保留旧 adapter 行为，上层未切换前老路径仍可用。
4. **启动构建 historical 与进度提示**：根据持仓/交易流水找最早持有日期，按资产批量补齐每日 close；维护 `total_items/completed_items/percent/current_symbol`，后续启动只补缺口。
5. **路由表与适配器清理**：固定 US→FMP、HK→AkShare、CN_A→Tushare；adapter 只负责 historical 缺口补齐、显式 live 请求和结构化错误。
6. **`asset/app/api.py` 切换到新入口**：移除上面列出的常量与函数，前端响应字段从 `result.raw` 取；实现“live 成功后不被 close 覆盖”的展示规则。
7. **registry 锁与生命周期**：去掉 `_sync_provider_registry` 在切换数据源时的重建。

### 4.2 测试
- 单元：`tests/test_provider_router.py` 覆盖 symbol→market 推断、`mode=auto/live/close` 口径决策、10 分钟 live 采样节点、stale fallback。
- 单元：`tests/test_historical_prices.py` 覆盖最早持有日期推断、首次启动历史补齐、重复启动只补缺口、补齐百分比计算。
- 集成：`tests/test_asset_api_mvp.py` 增加 case：debug/live 切换不清空 historical；同一 10 分钟采样节点内不会重复拉取 live；live 成功后刷新不会被 close 覆盖。
- 回归：确认 PRICE 路径不再读写 `provider_cache.csv`，旧文件存在时不会影响 `historical_prices.csv` 查询结果。
- 手工：`py -m providers.probe --category PRICE --symbol 300750 --market CN_A` 必须命中 `tushare`，而不是 `mock`。
- 回归：现有 `tests/test_asset_api_mvp.py` 全部通过。

### 4.3 文档
- 更新 [providers/README.md](alpha_lite/providers/README.md)：新增 `get_latest_price` 调用样例。
- 更新 [memory/provider/adapter_standard.md](alpha_lite/memory/provider/adapter_standard.md)：记录路由表、口径决策、historical 表契约、`ProviderResult.raw` 字段规范。
- 更新 [memory/index.md](alpha_lite/memory/index.md) 索引。

---

## 五、非目标（本轮不做）

- 不引入数据库（继续使用 CSV/JSON）。
- 不实现 HK 实时行情（保持日线 close）。
- 不做多用户/多进程 historical 写入协调；本轮只保证单进程内按批次去重和幂等补齐。
- 不重写 FX/POSITIONS/VALUATION_DCF 路径（本轮只动 `PRICE` 入口与 `historical_prices.csv`；FX 后续可单独设计历史表）。
