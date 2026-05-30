from typing import Dict, List, Optional, Set, Tuple
from providers.base import PriceProvider, FXProvider, PositionsProvider
from providers.contracts import DataRequest, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus

class ProviderRegistry:
    def __init__(self):
        self._price_providers: Dict[str, PriceProvider] = {}
        self._fx_providers: Dict[str, FXProvider] = {}
        self._pos_providers: Dict[str, PositionsProvider] = {}
        self._providers: Dict[str, object] = {}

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
