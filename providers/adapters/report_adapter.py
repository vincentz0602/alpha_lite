from typing import List

from providers.adapters.base import ProviderAdapter
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderResult
from providers.report import ReportProvider


class ReportAdapter(ProviderAdapter):
    provider_id = "report"
    provider_name = "Report Provider"
    priority = 800

    def __init__(self, provider: ReportProvider):
        self.provider = provider

    def capabilities(self) -> List[ProviderCapability]:
        return [
            ProviderCapability(DataCategory.POSITIONS, (Market.MANUAL, Market.GLOBAL), (AssetType.UNKNOWN,), notes="Positions parsed from markdown report"),
            ProviderCapability(DataCategory.PRICE, (Market.MANUAL, Market.GLOBAL), (AssetType.UNKNOWN,), notes="Manual prices parsed from markdown report"),
            ProviderCapability(DataCategory.FX, (Market.GLOBAL,), (AssetType.FX, AssetType.UNKNOWN), notes="Manual FX parsed from markdown report"),
        ]

    def fetch(self, request: DataRequest) -> ProviderResult:
        try:
            if request.category == DataCategory.POSITIONS:
                return ProviderResult.success(self.provider_id, self.provider.get_positions(request.as_of), request.as_of)
            if request.category == DataCategory.PRICE and request.symbol:
                price = self.provider.get_price(request.symbol, request.as_of)
                if price is None:
                    return ProviderResult.failure(self.provider_id, f"No report price for {request.symbol}")
                return ProviderResult.success(self.provider_id, price, request.as_of)
            if request.category == DataCategory.FX and request.currency and request.target_currency:
                return ProviderResult.success(self.provider_id, self.provider.get_fx_rate(request.currency, request.target_currency, request.as_of), request.as_of)
        except Exception as error:
            return ProviderResult.failure(self.provider_id, str(error))
        return super().fetch(request)