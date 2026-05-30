# Providers

`alpha_lite.providers` exposes market, fundamental, portfolio, and valuation data through a standard `DataRequest -> registry.fetch(...) -> ProviderResult` flow.

## Read First

Provider standards and API details live in repo-local memory:

- [../memory/index.md](../memory/index.md) - memory directory index and reading rules.
- [../memory/provider/adapter_standard.md](../memory/provider/adapter_standard.md) - provider adapter coding standard.
- [../memory/provider/fmp_api_doc.md](../memory/provider/fmp_api_doc.md) - FMP endpoint, field, and derived valuation baseline.

Use this README as a module entry point only. Update the memory docs when adding categories, fields, endpoints, providers, derived formulas, token rules, cache rules, or app-facing calling patterns.

## Current Providers

| Provider | Role | Package / Adapter |
| --- | --- | --- |
| `fmp` | US equity/ETF quote, fundamentals, analyst estimates, DCF, reverse DCF | `providers/fmp/`, `providers/adapters/fmp_adapter.py` |
| `tushare` | China A-share and HK daily prices | `providers/tushare/`, `providers/adapters/tushare_adapter.py` |
| `report` | Manual positions, prices, and FX from markdown reports | `providers/report.py`, `providers/adapters/report_adapter.py` |
| `mock` | Development fallback price and FX | `providers/mock.py`, `providers/adapters/mock_adapter.py` |

## Calling Pattern

```python
from providers.contracts import AssetType, DataCategory, DataRequest, Market
from providers.registry import registry

result = registry.fetch(DataRequest(
    category=DataCategory.PRICE,
    symbol="NVDA",
    market=Market.US,
    asset_type=AssetType.EQUITY,
))
```

Application/business code should call through `registry.fetch(...)`, not raw backend clients such as `FMPClient` or `TushareProvider`.

## Probe Commands

```powershell
py -m providers.probe
py -m providers.probe --category PRICE --symbol NVDA --market US
py -m providers.probe --category VALUATION_DCF --symbol NVDA --market US
py -m providers.probe --category PRICE --symbol 600519 --market CN_A
```

## Credentials

Secrets are not stored in project docs or `alpha_lite/.env`.

- FMP: `alpha_lite/token/fmp.env` or `alpha_lite/token/.env`
- Tushare: `alpha_lite/token/tushare.env`, `alpha_lite/token/.env`, or `TUSHARE_TOKEN` environment variable

`tushare.env` may contain either `TUSHARE_TOKEN=...` or the raw token on a single line. Token values must not be committed or copied into docs.
