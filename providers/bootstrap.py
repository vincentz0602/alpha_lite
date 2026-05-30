from pathlib import Path
from typing import List, Optional

from providers.adapters.fmp_adapter import FMPAdapter
from providers.adapters.mock_adapter import MockAdapter
from providers.adapters.report_adapter import ReportAdapter
from providers.mock import MockPricingProvider
from providers.registry import ProviderRegistry, registry
from providers.report import ReportProvider


def register_standard_providers(
    report_path: str | Path,
    cache_path: str | Path,
    target_registry: Optional[ProviderRegistry] = None,
    include_optional: bool = True,
) -> List[str]:
    """Register legacy providers and capability-aware adapters for the app."""
    active_registry = target_registry or registry
    registered: List[str] = []

    report_provider = ReportProvider(report_path)
    active_registry.register_fx_provider("report", report_provider)
    active_registry.register_price_provider("report", report_provider)
    active_registry.register_positions_provider("report", report_provider)
    active_registry.register(ReportAdapter(report_provider))
    registered.append("report")

    mock_provider = MockPricingProvider(cache_path)
    active_registry.register_fx_provider("mock", mock_provider)
    active_registry.register_price_provider("mock", mock_provider)
    active_registry.register(MockAdapter(mock_provider))
    registered.append("mock")

    if include_optional:
        active_registry.register(FMPAdapter())
        registered.append("fmp")

        try:
            from providers.adapters.akshare_adapter import AkShareAdapter

            active_registry.register(AkShareAdapter())
            registered.append("akshare")
        except Exception as error:
            print(f"Warning: AkShare provider skipped: {error}")

        try:
            from providers.adapters.tushare_adapter import TushareAdapter

            active_registry.register(TushareAdapter())
            registered.append("tushare")
        except Exception as error:
            print(f"Warning: Tushare provider skipped: {error}")

    return registered