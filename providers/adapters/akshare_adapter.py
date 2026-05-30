from datetime import date
from typing import List, Optional

from providers.adapters.base import ProviderAdapter
from providers.akshare.client import AkShareProvider
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus


class AkShareAdapter(ProviderAdapter):
    provider_id = "akshare"
    provider_name = "AkShare"
    priority = 15

    def __init__(self, provider: Optional[AkShareProvider] = None):
        self.provider = provider or AkShareProvider()

    def capabilities(self) -> List[ProviderCapability]:
        return [
            ProviderCapability(DataCategory.PRICE, (Market.HK,), (AssetType.EQUITY, AssetType.ETF), historical=True, notes="HK daily close via stock_hk_daily"),
        ]

    def healthcheck(self) -> ProviderHealth:
        if getattr(self.provider, "ak", None) is None:
            return ProviderHealth(self.provider_id, ProviderStatus.ERROR, getattr(self.provider, "last_error", "") or "akshare unavailable")
        return ProviderHealth(self.provider_id, ProviderStatus.OK)

    def fetch(self, request: DataRequest) -> ProviderResult:
        if request.category != DataCategory.PRICE or request.market != Market.HK or not request.symbol:
            return super().fetch(request)
        try:
            data = self.provider.get_hk_daily_close(request.symbol, request.as_of or date.today())
            if data is None:
                return ProviderResult.failure(self.provider_id, getattr(self.provider, "last_error", "") or f"No AkShare HK price returned for {request.symbol}")
            raw = dict(data)
            raw["price_kind"] = request.params.get("price_kind", "previous_close")
            return ProviderResult.success(self.provider_id, data["price"], request.as_of, raw=raw)
        except Exception as error:
            return ProviderResult.failure(self.provider_id, str(error))