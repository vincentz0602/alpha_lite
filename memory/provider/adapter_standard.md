# Provider Adapter Standard

This is the coding standard for `alpha_lite.providers`. Follow it when adding providers, adding fields, creating new `DataCategory` values, implementing cache, or calling provider data from other modules/apps.

## Responsibility Boundary

Provider layer responsibilities:

- Fetch data from backend APIs or manual sources.
- Normalize backend-specific fields into app-facing shapes.
- Preserve raw backend payloads when useful for audit/debug.
- Declare capabilities so callers can know whether a provider supports a request.
- Return explicit errors and warnings when data is missing, unavailable, permission-limited, or unsupported.
- Implement documented derived calculations when direct API data is unavailable.

Provider layer must not:

- Implement UI behavior.
- Hide missing market data by silently returning `0`.
- Force application code to import backend clients such as `FMPClient` or `TushareProvider`.
- Store secrets in project `.env` or docs.

Application code should call providers through:

```python
result = registry.fetch(DataRequest(...))
```

When a workflow must reject development or manual fallback providers, constrain routing through the registry rather than calling adapters or backend clients directly:

```python
result = registry.fetch(DataRequest(...), allowed_provider_ids={"fmp"})
```

For portfolio estimate workflows that need the latest completed US trading session instead of live/intraday quote data, use `DataCategory.PRICE` with a provider-agnostic parameter:

```python
result = registry.fetch(
    DataRequest(..., params={"price_kind": "previous_close"}),
    allowed_provider_ids={"fmp"},
)
```

For current-return estimate workflows during regular US market hours, use `DataCategory.PRICE` with `params={"price_kind": "live"}` and `allowed_provider_ids={"fmp"}`. If the live quote fails or the US market is closed, application code should fall back to `params={"price_kind": "previous_close"}` and surface the resulting source label.

For portfolio currency conversion, use `DataCategory.FX` with the latest completed FX trading day close:

```python
result = registry.fetch(
    DataRequest(
        category=DataCategory.FX,
        market=Market.GLOBAL,
        asset_type=AssetType.FX,
        currency="USD",
        target_currency="CNY",
        params={"rate_kind": "previous_close"},
    ),
    allowed_provider_ids={"fmp"},
)
```

Supported Alpha Lite FX pairs are USD/CNY, CNY/USD, HKD/CNY, and CNY/HKD. Applications should surface provider errors and avoid mock FX for persisted or displayed CNY valuations.

Do not call raw backend clients from app/business modules unless you are writing provider internals or diagnostics.

## Core Contracts

Source: `providers/contracts.py`.

| Contract | Purpose |
| --- | --- |
| `DataCategory` | Stable app-facing request category, such as `PRICE`, `CASH_FLOW`, `VALUATION_DCF`. |
| `Market` | Normalized market enum, such as `US`, `CN_A`, `HK`, `GLOBAL`, `MANUAL`. |
| `AssetType` | Normalized asset type, such as `EQUITY`, `ETF`, `FUND`, `CASH`, `FX`. |
| `DataRequest` | The complete request object passed to `registry.fetch`. |
| `ProviderCapability` | A provider's declared support for category, market, asset type, history, and credential requirements. |
| `ProviderHealth` | Provider readiness/credential status. |
| `ProviderResult` | Standard data/error return type. |

## DataRequest Standard

Use all fields that are relevant to routing and reproducibility.

```python
DataRequest(
    category=DataCategory.PRICE,
    symbol="NVDA",
    market=Market.US,
    asset_type=AssetType.EQUITY,
    currency="USD",
    target_currency=None,
    as_of=date.today(),
    period="annual",
    limit=5,
    fields=("price", "marketCap"),
    params={},
)
```

Rules:

- `category` is required.
- `symbol` is required for asset-specific market/fundamental/valuation data.
- `market` should be explicit when known; avoid `UNKNOWN` in app code.
- `asset_type` should be explicit when known; use `infer_asset_type` only as a fallback.
- `fields` is the app-requested projection. Adapters may ignore it initially, but new APIs should honor it where practical.
- `params` is for provider-agnostic optional knobs. Do not put provider-specific secrets in `params`.

## ProviderResult Standard

Success:

```python
ProviderResult.success(
    source="fmp",
    data={"price": 215.33},
    as_of=request.as_of,
    raw=raw_quote,
    warnings=[],
)
```

Failure:

```python
ProviderResult.failure(
    source="fmp",
    error="FMP request failed: cash-flow-statement HTTP 402: ...",
)
```

Rules:

- `data` contains normalized fields used by application code.
- `raw` contains raw backend payloads when useful for debugging or audit.
- `error` must be clear enough to explain unsupported category/market/asset type, missing credential, permission issue, or backend failure.
- `warnings` should record non-fatal fallbacks, partial data, stale data, or derived approximations.

## Directory Conventions

Provider raw client package:

```text
providers/{provider_id}/__init__.py
providers/{provider_id}/client.py
```

Adapter:

```text
providers/adapters/{provider_id}_adapter.py
```

Examples:

```text
providers/fmp/client.py
providers/adapters/fmp_adapter.py
providers/tushare/client.py
providers/adapters/tushare_adapter.py
```

Provider ids are lowercase and stable: `fmp`, `tushare`, `report`, `mock`.

## Adding A Provider

1. Create `providers/{provider_id}/client.py` for raw backend API calls.
2. Create `providers/adapters/{provider_id}_adapter.py`.
3. Implement `provider_id`, `provider_name`, and `priority`.
4. Implement `capabilities()` with explicit `ProviderCapability` rows.
5. Implement `healthcheck()` for credentials/package availability.
6. Implement `fetch(request)` and return `ProviderResult`.
7. Register the adapter in `providers/bootstrap.py`.
8. Update `memory/provider/fmp_api_doc.md` or a provider-specific API doc if applicable.
9. Validate with `python -m providers.probe`.

## Adding A DataCategory

1. Add the enum to `DataCategory` in `providers/contracts.py`.
2. Document the app-facing normalized output schema.
3. Document backend support in the API doc: direct, derived, unsupported, or planned.
4. Implement backend client methods if required.
5. Add adapter `fetch` handling.
6. Add `ProviderCapability` rows.
7. Add or update probe examples.
8. Run compile and route validation.

## Adding Fields To An Existing Request

1. Update the API doc with field name, source endpoint, source field, type, and availability.
2. Decide whether the field is direct or derived.
3. If derived, document source fields and formula.
4. Implement normalization in the adapter or valuation helper.
5. Preserve raw payload for audit where practical.
6. Add warnings if the field is approximate, fallback-derived, or plan-limited.

## Field Normalization Rules

- Prefer stable app-facing field names over backend field names.
- Keep backend-specific field names in `raw` unless they are already accepted as normalized names.
- Do not change normalized field names casually; treat them as an application contract.
- If backend data shape changes, adapt inside the adapter, not in app code.
- If multiple providers support the same category, return compatible normalized schemas.

## Derived Field Rules

Any derived field must be documented with:

- Derived output name.
- Source provider and endpoint.
- Source fields.
- Formula or fallback hierarchy.
- Known limitations.

Example:

```text
latest_free_cash_flow:
1. cash-flow-statement.freeCashFlow
2. netCashProvidedByOperatingActivities + capitalExpenditure
3. key-metrics.enterpriseValue / key-metrics.evToFreeCashFlow
4. key-metrics.marketCap * key-metrics.freeCashFlowYield
```

## Error And Credential Rules

- Missing API key/token: `ProviderStatus.MISSING_CREDENTIAL`.
- Missing optional package: skip optional provider in bootstrap and print a clear warning.
- Backend permission/rate issue: return failed `ProviderResult` with status/body excerpt when available.
- Unsupported request: return failed `ProviderResult` explaining category, market, and asset type.
- App code should not convert provider failures to `0` unless the business rule explicitly says so and logs the failure.

## Cache Layer Standard

Cache belongs around adapters at the router/provider boundary, not inside raw API clients.

Cache key:

```text
provider_id + DataCategory + symbol + market + asset_type + currency/target_currency + as_of + period + limit + fields + params
```

Cache value:

```text
ProviderResult.data + raw + source + as_of + warnings + fetched_at
```

Default TTL guidance:

| Category | TTL |
| --- | --- |
| latest `PRICE` | 5-30 minutes |
| historical `PRICE` | 7-30 days |
| `FX` spot | 30-120 minutes |
| statements / metrics / estimates | 1-7 days |
| DCF / reverse DCF | 1 day or until input data refreshes |

Cache successful results by default. Failed results should not be cached unless explicitly handling short-lived rate-limit protection.

## App Consumption Standard

Use:

```python
request = DataRequest(
    category=DataCategory.VALUATION_DCF,
    symbol="NVDA",
    market=Market.US,
    asset_type=AssetType.EQUITY,
)
result = registry.fetch(request)
```

Do not use:

```python
FMPClient().quote("NVDA")
```

outside provider internals, probes, or one-off diagnostics.

## Validation Checklist

Run these after provider changes:

```powershell
py -m py_compile providers\contracts.py providers\registry.py providers\bootstrap.py providers\probe.py
py -m py_compile providers\fmp\client.py providers\fmp\dcf.py providers\adapters\fmp_adapter.py
py -m py_compile providers\tushare\client.py providers\adapters\tushare_adapter.py
py -m providers.probe
py -m providers.probe --category PRICE --symbol NVDA --market US
py -m providers.probe --category VALUATION_DCF --symbol NVDA --market US
py -m providers.probe --category PRICE --symbol 600519 --market CN_A
```

Also search for stale provider names or secrets when removing providers or moving credentials.
