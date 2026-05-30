from typing import List

from providers.contracts import DataRequest, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus


class ProviderAdapter:
    provider_id = "base"
    provider_name = "Base Provider"
    priority = 100

    def capabilities(self) -> List[ProviderCapability]:
        return []

    def supports(self, request: DataRequest) -> bool:
        return any(capability.supports(request) for capability in self.capabilities())

    def healthcheck(self) -> ProviderHealth:
        return ProviderHealth(self.provider_id, ProviderStatus.OK)

    def fetch(self, request: DataRequest) -> ProviderResult:
        return ProviderResult.failure(self.provider_id, f"{self.provider_id} does not implement {request.category.value}")