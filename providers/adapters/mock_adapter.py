from datetime import date
from typing import List, Optional

from providers.adapters.base import ProviderAdapter
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderResult
from providers.mock import MockPricingProvider


class MockAdapter(ProviderAdapter):
    provider_id = "mock"
    provider_name = "Mock Provider"
    priority = 900

    def __init__(self, provider: Optional[MockPricingProvider] = None):
        self.provider = provider

    def capabilities(self) -> List[ProviderCapability]:
        return [
            ProviderCapability(DataCategory.PRICE, (Market.GLOBAL,), (AssetType.UNKNOWN,), notes="Development fallback price"),
            ProviderCapability(DataCategory.FX, (Market.GLOBAL,), (AssetType.UNKNOWN,), notes="Development fallback FX"),
        ]

    def fetch(self, request: DataRequest) -> ProviderResult:
        if self.provider is None:
            return ProviderResult.failure(self.provider_id, "Mock provider is not configured")
        try:
            if request.category == DataCategory.PRICE and request.symbol:
                price = self.provider.get_price(request.symbol, request.as_of or date.today())
                if price is None:
                    return ProviderResult.failure(self.provider_id, f"No mock price for {request.symbol}")
                return ProviderResult.success(self.provider_id, price, request.as_of)
            if request.category == DataCategory.FX and request.currency and request.target_currency:
                return ProviderResult.success(self.provider_id, self.provider.get_fx_rate(request.currency, request.target_currency, request.as_of or date.today()), request.as_of)
        except Exception as error:
            return ProviderResult.failure(self.provider_id, str(error))
        return super().fetch(request)