import argparse
from datetime import date
from pathlib import Path
from typing import Optional

from providers.bootstrap import register_standard_providers
from providers.contracts import AssetType, DataCategory, DataRequest, Market, infer_asset_type, normalize_market
from providers.registry import registry


def _default_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    return root / "asset" / "report" / "Asset_Allocation_Report-v1.md", root / "asset" / ".provider_probe_cache.csv"


def _parse_category(value: Optional[str]) -> Optional[DataCategory]:
    if not value:
        return None
    return DataCategory[value.upper()]


def _parse_market(value: Optional[str]) -> Market:
    if not value:
        return Market.UNKNOWN
    if value.upper() in Market.__members__:
        return Market[value.upper()]
    return normalize_market(value)


def _parse_asset_type(value: Optional[str], symbol: Optional[str], market: Market) -> AssetType:
    if value:
        return AssetType[value.upper()]
    return infer_asset_type(symbol, market)


def print_inventory() -> None:
    health = registry.healthchecks()
    for provider in registry.providers():
        provider_id = provider.provider_id
        check = health[provider_id]
        print(f"Provider: {provider_id} ({provider.provider_name})")
        print(f"Status: {check.status.value}{f' - {check.message}' if check.message else ''}")
        print("Capabilities:")
        for capability in provider.capabilities():
            markets = ",".join(market.value for market in capability.markets)
            asset_types = ",".join(asset_type.value for asset_type in capability.asset_types)
            credential = " requires_credentials" if capability.requires_credentials else ""
            historical = " historical" if capability.historical else ""
            notes = f" - {capability.notes}" if capability.notes else ""
            print(f"  - {capability.category.value}: markets={markets} asset_types={asset_types}{credential}{historical}{notes}")
        print()


def print_request_probe(request: DataRequest) -> None:
    print(f"Request: category={request.category.value} symbol={request.symbol} market={request.market.value} asset_type={request.asset_type.value}")
    matches = registry.find(request)
    if not matches:
        print("Matching providers: none")
    else:
        print("Matching providers: " + ", ".join(provider.provider_id for provider in matches))

    result = registry.fetch(request)
    print(f"Result: ok={result.ok} source={result.source}")
    if result.ok:
        data = result.data
        if isinstance(data, list):
            print(f"Data: list[{len(data)}]")
        elif isinstance(data, dict):
            print(f"Data keys: {list(data.keys())[:20]}")
        else:
            print(f"Data: {data}")
    else:
        print(f"Error: {result.error}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe alpha_lite provider capabilities and route a sample request.")
    parser.add_argument("--category", help="Data category, e.g. PRICE, VALUATION_DCF, CASH_FLOW")
    parser.add_argument("--symbol", help="Ticker or asset code, e.g. NVDA, 600519, 0700.HK")
    parser.add_argument("--market", help="Market, e.g. US, CN_A, HK, 美股, A股")
    parser.add_argument("--asset-type", help="Asset type, e.g. EQUITY, ETF, FUND")
    parser.add_argument("--currency", help="Source currency for FX requests")
    parser.add_argument("--target-currency", default="CNY", help="Target currency for FX requests")
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()

    report_path, cache_path = _default_paths()
    register_standard_providers(report_path, cache_path)

    category = _parse_category(args.category)
    if category is None:
        print_inventory()
        return

    market = _parse_market(args.market)
    asset_type = _parse_asset_type(args.asset_type, args.symbol, market)
    request = DataRequest(
        category=category,
        symbol=args.symbol,
        market=market,
        asset_type=asset_type,
        currency=args.currency,
        target_currency=args.target_currency,
        as_of=date.today(),
        limit=args.limit,
    )
    print_request_probe(request)


if __name__ == "__main__":
    main()