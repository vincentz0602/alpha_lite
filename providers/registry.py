from datetime import date, datetime, time as dt_time
from typing import Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from providers.base import PriceProvider, FXProvider, PositionsProvider
from providers.contracts import AssetType, DataCategory, DataRequest, Market, PriceQuery, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus, infer_asset_type, infer_market_from_symbol


PRICE_PROVIDER_BY_MARKET: Dict[Market, Set[str]] = {
    Market.US: {"fmp"},
    Market.HK: {"akshare"},
    Market.CN_A: {"tushare"},
    Market.MANUAL: {"report"},
}

class ProviderRegistry:
    def __init__(self):
        self._price_providers: Dict[str, PriceProvider] = {}
        self._fx_providers: Dict[str, FXProvider] = {}
        self._pos_providers: Dict[str, PositionsProvider] = {}
        self._providers: Dict[str, object] = {}
        self._historical_price_store: object = None

    def register(self, provider: object):
        self._providers[getattr(provider, "provider_id")] = provider

    def providers(self) -> List[object]:
        return sorted(self._providers.values(), key=lambda provider: getattr(provider, "priority", 100))

    def capabilities(self) -> Dict[str, List[ProviderCapability]]:
        return {getattr(provider, "provider_id"): provider.capabilities() for provider in self.providers()}

    def healthchecks(self) -> Dict[str, ProviderHealth]:
        checks: Dict[str, ProviderHealth] = {}
        for provider in self.providers():
            try:
                checks[getattr(provider, "provider_id")] = provider.healthcheck()
            except Exception as error:
                checks[getattr(provider, "provider_id")] = ProviderHealth(getattr(provider, "provider_id"), ProviderStatus.ERROR, str(error))
        return checks

    def find(self, request: DataRequest) -> List[object]:
        return [provider for provider in self.providers() if provider.supports(request)]

    def fetch(self, request: DataRequest, allowed_provider_ids: Optional[Set[str]] = None) -> ProviderResult:
        checked: List[Tuple[str, str]] = []
        for provider in self.find(request):
            provider_id = getattr(provider, "provider_id")
            if allowed_provider_ids is not None and provider_id not in allowed_provider_ids:
                continue
            health = provider.healthcheck()
            if health.status in {ProviderStatus.MISSING_CREDENTIAL, ProviderStatus.DISABLED, ProviderStatus.ERROR}:
                checked.append((provider_id, health.message or health.status.value))
                continue
            result = provider.fetch(request)
            if result.ok:
                return result
            checked.append((provider_id, result.error or "failed"))

        scope = f" in {sorted(allowed_provider_ids)}" if allowed_provider_ids is not None else ""
        reasons = "; ".join(f"{name}: {reason}" for name, reason in checked) or f"no provider declares support{scope}"
        return ProviderResult.failure("registry", f"No provider satisfied {request.category.value}: {reasons}")

    def use_historical_price_store(self, store: object) -> None:
        self._historical_price_store = store

    def get_latest_prices(self, items: List[PriceQuery], mode: str = "auto", allow_stale_days: int = 7) -> Dict[str, ProviderResult]:
        results: Dict[str, ProviderResult] = {}
        for item in items:
            results[item.symbol] = self.get_latest_price(
                item.symbol,
                market=item.market,
                asset_type=item.asset_type,
                as_of=item.as_of,
                mode=mode,
                allow_stale_days=allow_stale_days,
                currency_hint=item.currency_hint,
            )
        return results

    def get_latest_price(
        self,
        symbol: str,
        *,
        market: Optional[Market] = None,
        asset_type: Optional[AssetType] = None,
        as_of: Optional[date] = None,
        mode: str = "auto",
        allow_stale_days: int = 7,
        currency_hint: Optional[str] = None,
    ) -> ProviderResult:
        requested_date = as_of or date.today()
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            return ProviderResult.failure("registry", "symbol is required")

        resolved_market = self._resolve_market(normalized_symbol, market)
        if resolved_market == Market.UNKNOWN:
            return ProviderResult.failure("registry", f"Unable to infer market for {normalized_symbol}; pass market explicitly")
        resolved_asset_type = asset_type if asset_type and asset_type != AssetType.UNKNOWN else infer_asset_type(normalized_symbol, resolved_market)
        normalized_mode = str(mode or "auto").strip().lower()
        if normalized_mode not in {"auto", "live", "close"}:
            return ProviderResult.failure("registry", "mode must be auto, live, or close")

        price_kind = self._decide_price_kind(resolved_market, normalized_mode)
        if normalized_mode == "live" and price_kind != "live":
            result = self._historical_close(normalized_symbol, resolved_market, requested_date, allow_stale_days)
            if result is not None:
                return self._with_raw(result, price_kind="close", downgrade_reason="provider does not support live")
            return self._fetch_and_store_price(normalized_symbol, resolved_market, resolved_asset_type, requested_date, "close", currency_hint, allow_stale_days, downgrade_reason="provider does not support live")

        if price_kind == "close":
            result = self._historical_close(normalized_symbol, resolved_market, requested_date, allow_stale_days)
            if result is not None:
                return result
            return self._fetch_and_store_price(normalized_symbol, resolved_market, resolved_asset_type, requested_date, "close", currency_hint, allow_stale_days)

        sample_time = datetime.now(tz=ZoneInfo("America/New_York"))
        sample_bucket = self._sample_bucket(sample_time)
        if normalized_mode == "auto":
            sampled = self._historical_live_sample(normalized_symbol, resolved_market, sample_time.date(), sample_bucket)
            if sampled is not None:
                return sampled
        return self._fetch_and_store_price(
            normalized_symbol,
            resolved_market,
            resolved_asset_type,
            sample_time.date(),
            "live",
            currency_hint,
            allow_stale_days,
            sample_bucket=sample_bucket,
            sampled_at=sample_time.isoformat(timespec="seconds"),
        )

    def _fetch_and_store_price(
        self,
        symbol: str,
        market: Market,
        asset_type: AssetType,
        as_of: date,
        price_kind: str,
        currency_hint: Optional[str],
        allow_stale_days: int,
        *,
        sample_bucket: str = "",
        sampled_at: str = "",
        downgrade_reason: str = "",
    ) -> ProviderResult:
        allowed_provider_ids = PRICE_PROVIDER_BY_MARKET.get(market)
        provider_symbol = self._provider_price_symbol(symbol, market)
        request = DataRequest(
            category=DataCategory.PRICE,
            symbol=provider_symbol,
            market=market,
            asset_type=asset_type,
            currency=currency_hint,
            as_of=as_of,
            fields=("price",),
            params={"price_kind": "live" if price_kind == "live" else "previous_close"},
        )
        result = self.fetch(request, allowed_provider_ids=allowed_provider_ids)
        if result.ok:
            normalized = self._with_raw(result, price_kind=price_kind, sample_bucket=sample_bucket, sampled_at=sampled_at, downgrade_reason=downgrade_reason)
            normalized.raw["provider_symbol"] = provider_symbol
            store = self._historical_price_store
            if price_kind == "close" and store is not None and hasattr(store, "upsert_result"):
                store.upsert_result(symbol, market, as_of, price_kind, normalized, sample_bucket=sample_bucket, sampled_at=sampled_at)
            return normalized
        if price_kind == "close":
            stale = self._historical_close(symbol, market, as_of, allow_stale_days)
            if stale is not None:
                return stale
        return result

    def _historical_close(self, symbol: str, market: Market, as_of: date, allow_stale_days: int) -> Optional[ProviderResult]:
        store = self._historical_price_store
        if store is None or not hasattr(store, "latest_close"):
            return None
        return store.latest_close(symbol, market, as_of, allow_stale_days)

    def _historical_live_sample(self, symbol: str, market: Market, as_of: date, sample_bucket: str) -> Optional[ProviderResult]:
        store = self._historical_price_store
        if store is None or not hasattr(store, "live_sample"):
            return None
        return store.live_sample(symbol, market, as_of, sample_bucket)

    @staticmethod
    def _resolve_market(symbol: str, market: Optional[Market]) -> Market:
        if isinstance(market, Market) and market != Market.UNKNOWN:
            return market
        return infer_market_from_symbol(symbol)

    @staticmethod
    def _decide_price_kind(market: Market, mode: str) -> str:
        if mode == "live":
            return "live" if market == Market.US else "close"
        if mode == "close":
            return "close"
        if market == Market.US and ProviderRegistry._is_us_market_open():
            return "live"
        return "close"

    @staticmethod
    def _is_us_market_open(now: Optional[datetime] = None) -> bool:
        eastern = ZoneInfo("America/New_York")
        current = (now or datetime.now(tz=eastern)).astimezone(eastern)
        if current.weekday() >= 5:
            return False
        return dt_time(9, 30) <= current.time() < dt_time(16, 0)

    @staticmethod
    def _sample_bucket(value: datetime) -> str:
        bucket_minute = (value.minute // 10) * 10
        bucket = value.replace(minute=bucket_minute, second=0, microsecond=0)
        return bucket.isoformat(timespec="minutes")

    @staticmethod
    def _provider_price_symbol(symbol: str, market: Market) -> str:
        normalized = str(symbol or "").strip().upper()
        if market == Market.US and normalized == "SOGV":
            return "SGOV"
        return normalized

    @staticmethod
    def _with_raw(result: ProviderResult, *, price_kind: str, sample_bucket: str = "", sampled_at: str = "", downgrade_reason: str = "") -> ProviderResult:
        raw = dict(result.raw) if isinstance(result.raw, dict) else {}
        raw.update({
            "provider_id": result.source,
            "source_chain": raw.get("source_chain") or [f"{result.source}(ok)"],
            "price_kind": price_kind,
            "from_historical": bool(raw.get("from_historical", False)),
            "sample_bucket": sample_bucket or raw.get("sample_bucket", ""),
            "sampled_at": sampled_at or raw.get("sampled_at", ""),
        })
        if downgrade_reason:
            raw["downgrade_reason"] = downgrade_reason
        return ProviderResult.success(result.source, result.data, result.as_of, raw=raw, warnings=result.warnings)

    def register_price_provider(self, name: str, provider: PriceProvider):
        self._price_providers[name] = provider

    def register_fx_provider(self, name: str, provider: FXProvider):
        self._fx_providers[name] = provider

    def register_positions_provider(self, name: str, provider: PositionsProvider):
        self._pos_providers[name] = provider

    def get_price_provider(self, name: str) -> PriceProvider:
        return self._price_providers[name]

    def get_fx_provider(self, name: str) -> FXProvider:
        return self._fx_providers[name]
        
    def get_positions_provider(self, name: str) -> PositionsProvider:
        return self._pos_providers[name]

registry = ProviderRegistry()
