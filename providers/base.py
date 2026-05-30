from typing import List, Protocol, Dict, Optional
from datetime import date

from providers.contracts import DataRequest, ProviderCapability, ProviderHealth, ProviderResult

class FXProvider(Protocol):
    def get_fx_rate(self, from_curr: str, to_curr: str, dt: date) -> float:
        ...

class PriceProvider(Protocol):
    def get_price(self, asset_code: str, dt: date) -> Optional[float]:
        ...

class PositionsProvider(Protocol):
    def get_positions(self, dt: Optional[date] = None) -> Dict[str, float]:
        """Returns map of asset_code -> quantity"""
        ...

class BaseProvider(Protocol):
    provider_id: str
    provider_name: str
    priority: int

    def capabilities(self) -> List[ProviderCapability]:
        ...

    def supports(self, request: DataRequest) -> bool:
        ...

    def healthcheck(self) -> ProviderHealth:
        ...

    def fetch(self, request: DataRequest) -> ProviderResult:
        ...
