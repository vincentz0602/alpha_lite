from datetime import date
from typing import List, Optional

from providers.adapters.base import ProviderAdapter
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus
from providers.tushare.client import TushareProvider


class TushareAdapter(ProviderAdapter):
    provider_id = "tushare"
    provider_name = "Tushare"
    priority = 20

    def __init__(self, provider: Optional[TushareProvider] = None):
        self.provider = provider or TushareProvider()

    def capabilities(self) -> List[ProviderCapability]:
        return [
            ProviderCapability(DataCategory.PRICE, (Market.CN_A,), (AssetType.EQUITY, AssetType.ETF), historical=True, requires_credentials=True, notes="A-share daily price depending on token permissions"),
        ]

    def healthcheck(self) -> ProviderHealth:
        if getattr(self.provider, "pro", None) is None:
            return ProviderHealth(self.provider_id, ProviderStatus.MISSING_CREDENTIAL, "TUSHARE_TOKEN is not configured")
        return ProviderHealth(self.provider_id, ProviderStatus.OK)

    def fetch(self, request: DataRequest) -> ProviderResult:
        if request.category != DataCategory.PRICE or not request.symbol:
            return super().fetch(request)
        try:
            data = self.provider.get_daily_close(request.symbol, request.as_of or date.today(), request.market)
            if data is None:
                return ProviderResult.failure(self.provider_id, getattr(self.provider, "last_error", "") or f"No Tushare price returned for {request.symbol}")
            raw = dict(data.get("raw") or {})
            raw.update({
                "date": data.get("date", ""),
                "ts_code": data.get("ts_code", request.symbol),
                "endpoint": data.get("endpoint", "daily"),
                "price_kind": request.params.get("price_kind", "previous_close"),
            })
            return ProviderResult.success(self.provider_id, data["price"], request.as_of, raw=raw)
        except Exception as error:
            return ProviderResult.failure(self.provider_id, str(error))