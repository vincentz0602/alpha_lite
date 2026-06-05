# FMP Adapter API Doc

This document is the FMP baseline API catalog for provider adapters. It maps FMP stable endpoints to `DataCategory`, key fields, normalized outputs, derived formulas, and known gaps.

FMP is the current baseline provider for US equity/ETF quote, fundamentals, analyst estimates, DCF, and reverse DCF.

## Credentials

FMP credentials must live outside project `.env` files.

Accepted local token files:

```text
alpha_lite/token/fmp.env
alpha_lite/token/.env
```

Required variable name: `FMP_API_KEY`.

Do not document or commit token values. `providers/fmp/client.py` reads token files with `utf-8-sig` because PowerShell-created env files may include a BOM.

## Client Files

| File | Role |
| --- | --- |
| `providers/fmp/client.py` | Raw FMP stable API client and endpoint helpers. |
| `providers/fmp/dcf.py` | Internal DCF, scenario DCF, and reverse DCF calculations. |
| `providers/adapters/fmp_adapter.py` | Maps `DataRequest` categories to FMP client and valuation calls. |

## Endpoint Catalog

### FX

| Item | Value |
| --- | --- |
| `DataCategory` | `FX` |
| Request params | `params={"rate_kind": "previous_close"}` |
| Method | `client.previous_fx_close(currency, target_currency, as_of)` |
| FMP path | `/stable/historical-price-eod/full` |
| Symbols verified | `USDCNY`, `CNYUSD`, `HKDCNY`, `CNYHKD` |
| Market | `Market.GLOBAL` |
| Asset types | `FX`, `UNKNOWN` |
| Normalized output | `ProviderResult.data = close` |
| Raw payload | Latest row before `as_of`, including `date`, `open`, `high`, `low`, `close`, `volume` |
| Support | Direct |

Verified 2026-05-25 behavior: the endpoint returns the previous completed trading day close for USD/CNY, CNY/USD, HKD/CNY, and CNY/HKD. `forex-quote` was probed and returned HTTP 404, so FX should use historical EOD rather than a realtime/quote-specific endpoint.

Alpha Lite consumption rule: portfolio and asset value calculations that need USD/HKD conversion should request `DataCategory.FX` through `registry.fetch(...)` with `allowed_provider_ids={"fmp"}` and `params={"rate_kind": "previous_close"}`. Do not silently fall back to mock FX for CNY valuation.

### PRICE

| Item | Value |
| --- | --- |
| `DataCategory` | `PRICE` |
| Method | `client.quote(symbol)` |
| FMP path | `/stable/quote` |
| Params | `symbol` |
| Market | `Market.US` |
| Asset types | `EQUITY`, `ETF` |
| Support | Direct |

Live current-return support:

| Item | Value |
| --- | --- |
| `DataCategory` | `PRICE` |
| Request params | `params={"price_kind": "live"}` or no `previous_close` flag |
| Method | `client.quote(symbol)` |
| FMP path | `/stable/quote` |
| Normalized output | `ProviderResult.data = quote["price"]` |
| Raw payload | Full quote row; app code tags `raw["price_kind"] = "live"` |
| Use case | Current-return estimate while US regular session is open |

Alpha Lite current-return fallback rule: during US regular session (America/New_York 09:30-16:00 on weekdays), request live quote first. If the quote fails, or when the session is closed, request `price_kind="previous_close"`. Live quote cache TTL is shorter than previous-close cache TTL.

Previous-close estimate support:

| Item | Value |
| --- | --- |
| `DataCategory` | `PRICE` |
| Request params | `params={"price_kind": "previous_close"}` |
| Method | `client.previous_close(symbol, as_of)` |
| FMP path | `/stable/historical-price-eod/full` |
| Params | `symbol`, `from`, `to` |
| Normalized output | `ProviderResult.data = close` |
| Raw payload | Latest row before `as_of`, including `date`, `open`, `high`, `low`, `close`, `volume` |
| Use case | Yesterday or most recent previous trading-day close for portfolio estimate pages |

Verified limitation: `/stable/historical-price-eod/full` and `/stable/historical-price-eod/light` may return HTTP 402 for some symbols under the current subscription. This has been observed for `PDD`, `EH`, `BTG`, `TME`, and `SGOV`; `NVDA` succeeds. Application code should surface the provider error and must not silently replace it with mock data.

Important FMP fields:

| Field | Meaning | Current Normalization |
| --- | --- | --- |
| `symbol` | Ticker | raw only unless requested later |
| `name` | Company/security name | raw |
| `price` | Latest quote price | `ProviderResult.data` for `PRICE` currently returns this float |
| `changePercentage` | Daily percentage change | raw |
| `change` | Daily price change | raw |
| `volume` | Latest volume | raw |
| `dayLow` / `dayHigh` | Daily low/high | raw |
| `yearLow` / `yearHigh` | 52-week low/high | raw |
| `marketCap` | Market capitalization | raw, used in share-count fallback |
| `open` | Open price | raw |
| `previousClose` | Previous close | raw |
| `exchange` | Exchange code/name | raw |

Historical EOD fields used by `price_kind="previous_close"`:

| Field | Meaning | Current Normalization |
| --- | --- | --- |
| `date` | EOD trading date | `ProviderResult.raw["date"]` |
| `close` | Previous trading-day close | `ProviderResult.data` |
| `open` / `high` / `low` | EOD OHLC values | raw |
| `volume` | EOD volume | raw |

Current adapter behavior:

```text
ProviderResult.data = quote["price"]
ProviderResult.raw = full quote payload
```

When `request.params["price_kind"] == "previous_close"`:

```text
ProviderResult.data = historical_eod_row["close"]
ProviderResult.raw = historical_eod_row
```

Planned improvement: support `request.fields` projection and return a normalized dict when more than `price` is requested.

### PROFILE

| Item | Value |
| --- | --- |
| `DataCategory` | `PROFILE` |
| Method | `client.get("profile", symbol=symbol)` |
| FMP path | `/stable/profile` |
| Params | `symbol` |
| Support | Direct |

Important FMP fields:

| Field | Meaning |
| --- | --- |
| `symbol` | Ticker |
| `price` | Latest price repeated from quote context |
| `marketCap` | Market capitalization |
| `beta` | Beta |
| `lastDividend` | Last dividend |
| `range` | Trading range string |
| `companyName` | Company name |
| `currency` | Reporting/trading currency |
| `cik`, `isin`, `cusip` | Identifiers |
| `exchangeFullName` | Exchange display name |
| `industry`, `sector` | Classification |
| `country` | Country |
| `website` | Website |
| `description` | Business description |
| `ceo` | CEO |
| `fullTimeEmployees` | Employee count |
| `ipoDate` | IPO date |

Current adapter behavior returns raw profile payload as `ProviderResult.data`.

### INCOME_STATEMENT

| Item | Value |
| --- | --- |
| `DataCategory` | `INCOME_STATEMENT` |
| Method | `client.income_statement(symbol, period, limit)` |
| FMP path | `/stable/income-statement` |
| Params | `symbol`, `period`, `limit` |
| Support | Direct |

Important FMP fields:

| Field | Meaning | Used By |
| --- | --- | --- |
| `date` | Statement date | Sorting/audit |
| `fiscalYear` | Fiscal year | Future estimate alignment |
| `period` | Annual/quarter period | Audit |
| `revenue` | Revenue | DCF base revenue |
| `costOfRevenue` | Cost of revenue | Future margin work |
| `grossProfit` | Gross profit | Future margin work |
| `operatingIncome` | Operating income | Future FCFF work |
| `netIncome` | Net income | Diagnostics/future valuation |
| `eps`, `epsDiluted` | EPS | Diagnostics |
| `weightedAverageShsOut`, `weightedAverageShsOutDil` | Share count | Share fallback |

Current adapter behavior returns list of raw statement rows as `ProviderResult.data`.

### BALANCE_SHEET

| Item | Value |
| --- | --- |
| `DataCategory` | `BALANCE_SHEET` |
| Method | `client.get("balance-sheet-statement", symbol=symbol, period=period, limit=limit)` |
| FMP path | `/stable/balance-sheet-statement` |
| Params | `symbol`, `period`, `limit` |
| Support | Direct |

Important FMP fields:

| Field | Meaning | Potential Derived Use |
| --- | --- | --- |
| `cashAndCashEquivalents` | Cash | Net cash bridge |
| `shortTermInvestments` | Short-term investments | Net cash bridge |
| `totalCurrentAssets` | Current assets | Liquidity metrics |
| `totalAssets` | Total assets | Balance sheet analysis |
| `totalDebt` | Total debt | Net cash/debt bridge |
| `netDebt` | Net debt | Enterprise-to-equity bridge |
| `totalLiabilities` | Total liabilities | Leverage analysis |
| `totalEquity` | Equity | Book value / ROE checks |
| `commonStock` | Common stock | Audit |

Current DCF does not explicitly add net cash/debt to equity value. Future FCFF valuation should use these fields.

### CASH_FLOW

| Item | Value |
| --- | --- |
| `DataCategory` | `CASH_FLOW` |
| Method | `client.cash_flow_statement(symbol, period, limit)` |
| FMP path | `/stable/cash-flow-statement` |
| Params | `symbol`, `period`, `limit` |
| Support | Direct, but may be plan/rate limited |

Important FMP fields:

| Field | Meaning | Used By |
| --- | --- | --- |
| `netCashProvidedByOperatingActivities` | Operating cash flow | FCF fallback |
| `capitalExpenditure` | Capital expenditure, usually negative | FCF fallback |
| `freeCashFlow` | Free cash flow | Primary latest FCF source |
| `dividendsPaid` | Dividends paid | Capital return analysis |
| `commonStockRepurchased` | Buybacks | Capital return/share analysis |
| `depreciationAndAmortization` | D&A | Future FCFF work |

Known failure mode: FMP may return HTTP 402 for this endpoint depending on plan/rate limit. The DCF logic falls back to `KEY_METRICS` when possible.

### KEY_METRICS

| Item | Value |
| --- | --- |
| `DataCategory` | `KEY_METRICS` |
| Method | `client.key_metrics(symbol, period, limit)` |
| FMP path | `/stable/key-metrics` |
| Params | `symbol`, `period`, `limit` |
| Support | Direct |

Important FMP fields:

| Field | Meaning | Used By |
| --- | --- | --- |
| `marketCap` | Market capitalization | FCF fallback with yield |
| `enterpriseValue` | Enterprise value | FCF fallback with EV/FCF |
| `evToSales` | EV/Sales | Diagnostics |
| `evToOperatingCashFlow` | EV/OCF | Diagnostics |
| `evToFreeCashFlow` | EV/FCF | FCF fallback |
| `freeCashFlowYield` | FCF yield | FCF fallback |
| `debtToEquity` | Leverage ratio | Diagnostics |
| `roe` | Return on equity | Quality checks |
| `roic` | Return on invested capital | Quality checks |

Fallback formulas:

```text
latest_free_cash_flow = enterpriseValue / evToFreeCashFlow
latest_free_cash_flow = marketCap * freeCashFlowYield
```

### COMPANY_NEWS / INSIDER_TRADES

| Item | Value |
| --- | --- |
| Status | Subscription-blocked in current Alpha Lite environment |
| Stable API | Guessed `stable/stock-news`, `stable/news`, `stable/insider-trading` return HTTP 404 |
| Non-stable API | `api/v3/stock_news`, `api/v3/press-releases`, `api/v3/insider-trading`, `api/v4/insider-trading`, `api/v4/insider-roaster-statistic`, `api/v4/senate-disclosure-rss-feed` return HTTP 403 with the current key |
| Implication | Treat these as unavailable under the current FMP subscription; do not wire app-facing provider categories until access is confirmed |

Practical rule for Alpha Lite: under the current FMP key, `CompanyNews` and `InsiderTrade` should be considered blocked by subscription rather than missing only because of adapter work. The next decision is product-level: upgrade FMP access or use another provider for those two datasets.

### ANALYST_ESTIMATES

| Item | Value |
| --- | --- |
| `DataCategory` | `ANALYST_ESTIMATES` |
| Method | `client.analyst_estimates(symbol, period, limit)` |
| FMP path | `/stable/analyst-estimates` |
| Params | `symbol`, `period`, `limit` |
| Support | Direct |

Important FMP fields:

| Field | Meaning | Used By |
| --- | --- | --- |
| `date` | Estimate period date | Future year ordering |
| `revenueLow`, `revenueHigh`, `revenueAvg` | Revenue estimate range/average | Scenario DCF revenue projection |
| `ebitdaAvg` | EBITDA estimate average | Future FCFF work |
| `ebitAvg` | EBIT estimate average | Future FCFF work |
| `netIncomeAvg` | Net income estimate average | Diagnostics/future valuation |
| `epsAvg`, `epsHigh`, `epsLow` | EPS estimate range | Diagnostics |

Current DCF uses future `revenueAvg` rows after the latest reported fiscal year.

### VALUATION_DCF

| Item | Value |
| --- | --- |
| `DataCategory` | `VALUATION_DCF` |
| Official method | `client.fmp_discounted_cash_flow(symbol)` |
| Official FMP path | `/stable/discounted-cash-flow` |
| Params | `symbol` |
| Support | Direct official DCF + derived internal scenarios |

Official FMP fields:

| Field | Meaning |
| --- | --- |
| `symbol` | Ticker |
| `date` | FMP DCF date |
| `dcf` | FMP official DCF value/share |
| `Stock Price` | FMP stock price used by the endpoint |

Internal scenario DCF output:

| Field | Meaning |
| --- | --- |
| `scenario_name` | `bear`, `base`, `bull`, or custom |
| `price` | Current price |
| `shares_outstanding` | Share count used |
| `latest_free_cash_flow` | FCF baseline |
| `base_revenue` | Latest reported revenue |
| `fcf_margin` | FCF / revenue margin used |
| `projected_revenues` | Future revenue path |
| `projected_free_cash_flows` | Future FCF path |
| `discount_rate` | Scenario discount rate |
| `terminal_growth_rate` | Scenario terminal growth |
| `intrinsic_value_per_share` | Internal DCF value/share |
| `upside_pct` | Internal value vs current price |
| `data_source` | FCF source, such as `cash_flow_statement` or `key_metrics.evToFreeCashFlow` |

Default scenario assumptions live in `providers/fmp/dcf.py`.

### VALUATION_REVERSE_DCF

| Item | Value |
| --- | --- |
| `DataCategory` | `VALUATION_REVERSE_DCF` |
| FMP path | No direct endpoint |
| Support | Derived |

Formula:

```text
target_equity_value = current_price * shares_outstanding
solve growth_rate such that:
PV(projected FCF using constant growth_rate) + PV(terminal value) = target_equity_value
```

Output fields:

| Field | Meaning |
| --- | --- |
| `implied_growth_rate` | Constant FCF growth implied by current market price |
| `discount_rate` | Discount rate used |
| `terminal_growth_rate` | Terminal growth used |
| `years` | Projection years |
| `target_equity_value` | Price x shares |
| `solved_intrinsic_value_per_share` | Value/share after solving growth |

## Derived Field Rules

### Share Count Fallback

```text
1. quote.sharesOutstanding
2. income_statement.weightedAverageShsOutDil
3. income_statement.weightedAverageShsOut
4. quote.marketCap / quote.price
```

### Latest FCF Fallback

```text
1. cash_flow_statement.freeCashFlow
2. cash_flow_statement.netCashProvidedByOperatingActivities + cash_flow_statement.capitalExpenditure
3. key_metrics.enterpriseValue / key_metrics.evToFreeCashFlow
4. key_metrics.marketCap * key_metrics.freeCashFlowYield
```

### FCF Margin

```text
fcf_margin = latest_free_cash_flow / latest_revenue
```

### Scenario FCF

```text
projected_revenue = analyst_estimates.revenueAvg * scenario.revenue_multiplier
scenario_fcf_margin = max(base_fcf_margin + scenario.fcf_margin_adjustment, 0.01)
projected_fcf = projected_revenue * scenario_fcf_margin
```

### DCF Equity Value

```text
pv_forecast_fcf = sum(projected_fcf_year_n / (1 + discount_rate) ** n)
terminal_value = final_projected_fcf * (1 + terminal_growth_rate) / (discount_rate - terminal_growth_rate)
pv_terminal_value = terminal_value / (1 + discount_rate) ** years
equity_value = pv_forecast_fcf + pv_terminal_value
intrinsic_value_per_share = equity_value / shares_outstanding
```

Note: current internal DCF does not yet explicitly bridge enterprise value to equity value with net cash/debt from balance sheet.

## Probe Commands

```powershell
py -m providers.probe --category PRICE --symbol NVDA --market US
py -m providers.probe --category PROFILE --symbol NVDA --market US
py -m providers.probe --category INCOME_STATEMENT --symbol NVDA --market US
py -m providers.probe --category BALANCE_SHEET --symbol NVDA --market US
py -m providers.probe --category CASH_FLOW --symbol NVDA --market US
py -m providers.probe --category KEY_METRICS --symbol NVDA --market US
py -m providers.probe --category ANALYST_ESTIMATES --symbol NVDA --market US
py -m providers.probe --category VALUATION_DCF --symbol NVDA --market US
py -m providers.probe --category VALUATION_REVERSE_DCF --symbol NVDA --market US
```

Expected shape:

- `PRICE`: scalar price currently, raw quote retained by adapter.
- statement/metrics/estimates categories: list of dict rows.
- `VALUATION_DCF`: dict with `official` and `scenarios`.
- `VALUATION_REVERSE_DCF`: `ReverseDCFResult` dataclass.

## Known Gaps

| Need | Current Status | Planned Work |
| --- | --- | --- |
| Field projection for quote/profile/statements | `request.fields` exists but is not broadly enforced | Add projection helpers in adapter. |
| Historical FMP price | Not mapped | Add FMP historical endpoint and document fields. |
| Explicit enterprise-to-equity bridge | Balance sheet fields available, not used in DCF | Add net cash/debt adjustment. |
| Segment/geography revenue | Not mapped | Add endpoint after selecting FMP API. |
| FX | Not mapped | Add FMP forex endpoint or dedicated FX provider. |
| Tushare fundamental parity | Not part of FMP doc | Document separately if implemented. |
