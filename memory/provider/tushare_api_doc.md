# Tushare Provider API Doc

## Credential Rule

Tushare credentials are loaded from, in order:

1. `alpha_lite/token/tushare.env`
2. `alpha_lite/token/.env`
3. Existing `TUSHARE_TOKEN` environment variable

`tushare.env` supports either `TUSHARE_TOKEN=...` or a raw token line. Never copy token values into docs.

## PRICE: A-share Previous Close

| Item | Value |
| --- | --- |
| `DataCategory` | `PRICE` |
| Markets | `CN_A` |
| Asset types | `EQUITY`, `ETF` |
| Request params | `params={"price_kind": "previous_close"}` |
| Client method | `TushareProvider.get_daily_close(symbol, as_of, market)` |
| Tushare endpoint | `pro.daily(ts_code, start_date, end_date)` |
| Symbol normalization | `600519` -> `600519.SH`; `000001`/`300xxx` -> `.SZ` |
| Normalized output | `ProviderResult.data = close` |
| Raw payload | Latest row within lookback window, plus `date`, `ts_code`, `endpoint`, `price_kind` |

## PRICE: HK Previous Close

| Item | Value |
| --- | --- |
| `DataCategory` | `PRICE` |
| Markets | `HK` |
| Asset types | `EQUITY`, `ETF` |
| Request params | `params={"price_kind": "previous_close"}` |
| Client method | `TushareProvider.get_daily_close(symbol, as_of, market)` |
| Tushare endpoint | `pro.hk_daily(ts_code, start_date, end_date)` |
| Symbol normalization | `0700.HK` -> `00700.HK`; `700` -> `00700.HK` when market is `HK` |
| Normalized output | `ProviderResult.data = close` |
| Raw payload | Latest row within lookback window, plus `date`, `ts_code`, `endpoint`, `price_kind` |

## Current Permission Observation

The local token file loads successfully, but the current token may still lack access to paid/permissioned endpoints. Observed failures should be surfaced as provider errors, not silently replaced by mock data:

- `daily`: may return `抱歉，您没有接口(daily)访问权限`.
- `hk_daily`: may return `抱歉，您没有接口(hk_daily)访问权限`.

When called through `registry.fetch(...)` without `allowed_provider_ids`, routing may fall back to `report` or `mock`. User-facing current-return pages that explicitly need live provider prices constrain A/H price fetches to `allowed_provider_ids={"tushare"}` and surface the Tushare error while retaining recorded manual price as fallback.