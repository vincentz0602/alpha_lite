from typing import List, Optional

from providers.adapters.base import ProviderAdapter
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus
from providers.fmp.client import FMPClient
from providers.fmp.dcf import calculate_reverse_dcf, calculate_scenario_dcfs


class FMPAdapter(ProviderAdapter):
    provider_id = "fmp"
    provider_name = "Financial Modeling Prep"
    priority = 10

    def __init__(self, client: Optional[FMPClient] = None):
        self._client = client
        self._init_error: Optional[str] = None

    @property
    def client(self) -> Optional[FMPClient]:
        if self._client is None and self._init_error is None:
            try:
                self._client = FMPClient()
            except Exception as error:
                self._init_error = str(error)
        return self._client

    def capabilities(self) -> List[ProviderCapability]:
        us_equity = (Market.US,)
        equity_like = (AssetType.EQUITY, AssetType.ETF)
        return [
            ProviderCapability(DataCategory.PRICE, us_equity, equity_like, requires_credentials=True, notes="Quote endpoint"),
            ProviderCapability(DataCategory.FX, (Market.GLOBAL,), (AssetType.FX, AssetType.UNKNOWN), historical=True, requires_credentials=True, notes="Historical EOD FX close endpoint"),
            ProviderCapability(DataCategory.PROFILE, us_equity, equity_like, requires_credentials=True),
            ProviderCapability(DataCategory.INCOME_STATEMENT, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.BALANCE_SHEET, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.CASH_FLOW, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.KEY_METRICS, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.ANALYST_ESTIMATES, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.VALUATION_DCF, us_equity, equity_like, requires_credentials=True, notes="Official FMP DCF plus internal scenarios"),
            ProviderCapability(DataCategory.VALUATION_REVERSE_DCF, us_equity, equity_like, requires_credentials=True),
        ]

    def healthcheck(self) -> ProviderHealth:
        if self.client is None:
            return ProviderHealth(self.provider_id, ProviderStatus.MISSING_CREDENTIAL, self._init_error or "FMP client unavailable")
        return ProviderHealth(self.provider_id, ProviderStatus.OK)

    def fetch(self, request: DataRequest) -> ProviderResult:
        client = self.client
        if client is None:
            return ProviderResult.failure(self.provider_id, self._init_error or "FMP client unavailable")

        try:
            if request.category == DataCategory.FX:
                if not request.currency or not request.target_currency:
                    return ProviderResult.failure(self.provider_id, "currency and target_currency are required")
                fx_close = client.previous_fx_close(request.currency, request.target_currency, request.as_of)
                if not fx_close:
                    return ProviderResult.failure(self.provider_id, f"No previous FX close for {request.currency}/{request.target_currency}")
                return ProviderResult.success(self.provider_id, fx_close.get("close"), request.as_of, raw=fx_close)

            if not request.symbol:
                return ProviderResult.failure(self.provider_id, "symbol is required")

            if request.category == DataCategory.PRICE:
                if request.params.get("price_kind") == "previous_close":
                    previous_close = client.previous_close(request.symbol, request.as_of)
                    if not previous_close:
                        return ProviderResult.failure(self.provider_id, f"No previous close for {request.symbol}")
                    return ProviderResult.success(self.provider_id, previous_close.get("close"), request.as_of, raw=previous_close)
                quote = client.quote(request.symbol)
                return ProviderResult.success(self.provider_id, quote.get("price"), request.as_of, raw=quote)
            if request.category == DataCategory.PROFILE:
                return ProviderResult.success(self.provider_id, client.get("profile", symbol=request.symbol), request.as_of)
            if request.category == DataCategory.INCOME_STATEMENT:
                return ProviderResult.success(self.provider_id, client.income_statement(request.symbol, request.period, request.limit), request.as_of)
            if request.category == DataCategory.BALANCE_SHEET:
                return ProviderResult.success(self.provider_id, client.get("balance-sheet-statement", symbol=request.symbol, period=request.period, limit=request.limit), request.as_of)
            if request.category == DataCategory.CASH_FLOW:
                return ProviderResult.success(self.provider_id, client.cash_flow_statement(request.symbol, request.period, request.limit), request.as_of)
            if request.category == DataCategory.KEY_METRICS:
                return ProviderResult.success(self.provider_id, client.key_metrics(request.symbol, request.period, request.limit), request.as_of)
            if request.category == DataCategory.ANALYST_ESTIMATES:
                return ProviderResult.success(self.provider_id, client.analyst_estimates(request.symbol, request.period, request.limit), request.as_of)
            if request.category == DataCategory.VALUATION_DCF:
                scenarios = calculate_scenario_dcfs(client, request.symbol)
                official = client.fmp_discounted_cash_flow(request.symbol)
                return ProviderResult.success(self.provider_id, {"official": official, "scenarios": scenarios}, request.as_of)
            if request.category == DataCategory.VALUATION_REVERSE_DCF:
                base = calculate_scenario_dcfs(client, request.symbol)["base"]
                reverse = calculate_reverse_dcf(client, request.symbol, discount_rate=base.discount_rate, terminal_growth_rate=base.terminal_growth_rate)
                return ProviderResult.success(self.provider_id, reverse, request.as_of)
        except Exception as error:
            return ProviderResult.failure(self.provider_id, str(error))

        return super().fetch(request)