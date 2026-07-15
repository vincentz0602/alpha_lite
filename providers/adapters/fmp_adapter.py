from typing import Any, Dict, List, Optional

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
            ProviderCapability(DataCategory.PRICE_BARS, us_equity, equity_like, historical=True, requires_credentials=True, notes="Historical EOD OHLCV bars"),
            ProviderCapability(DataCategory.FX, (Market.GLOBAL,), (AssetType.FX, AssetType.UNKNOWN), historical=True, requires_credentials=True, notes="Historical EOD FX close endpoint"),
            ProviderCapability(DataCategory.PROFILE, us_equity, equity_like, requires_credentials=True),
            ProviderCapability(DataCategory.INCOME_STATEMENT, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.BALANCE_SHEET, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.CASH_FLOW, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.KEY_METRICS, us_equity, equity_like, historical=True, requires_credentials=True),
            ProviderCapability(DataCategory.FINANCIAL_METRICS, us_equity, equity_like, historical=True, requires_credentials=True, notes="Normalized financial metrics mapped from FMP ratios/key metrics/growth"),
            ProviderCapability(DataCategory.LINE_ITEMS, us_equity, equity_like, historical=True, requires_credentials=True, notes="Normalized line items mapped from statements"),
            ProviderCapability(DataCategory.COMPANY_FACTS, us_equity, equity_like, requires_credentials=True, notes="Partial company facts mapped from profile and statements"),
            ProviderCapability(DataCategory.MARKET_CAP, us_equity, equity_like, historical=True, requires_credentials=True, notes="Market cap with quote/key metrics/profile fallback"),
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
            if request.category == DataCategory.PRICE_BARS:
                start_date = request.params.get("start_date")
                end_date = request.params.get("end_date") or request.as_of
                if not start_date or not end_date:
                    return ProviderResult.failure(self.provider_id, "start_date and end_date are required for PRICE_BARS")
                bars = client.historical_price_bars(request.symbol, start_date, end_date)
                normalized_bars = [
                    {
                        "ticker": request.symbol,
                        "open": row.get("open"),
                        "close": row.get("close"),
                        "high": row.get("high"),
                        "low": row.get("low"),
                        "volume": row.get("volume"),
                        "time": row.get("date"),
                    }
                    for row in bars
                ]
                raw = {
                    "symbol": request.symbol,
                    "start_date": str(start_date),
                    "end_date": str(end_date),
                    "records": len(normalized_bars),
                }
                return ProviderResult.success(self.provider_id, normalized_bars, request.as_of, raw=raw)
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
            if request.category == DataCategory.FINANCIAL_METRICS:
                metrics = self._financial_metrics_payload(client, request)
                return ProviderResult.success(self.provider_id, metrics, request.as_of, raw={"symbol": request.symbol, "period": request.period, "records": len(metrics)})
            if request.category == DataCategory.LINE_ITEMS:
                rows = self._line_items_payload(client, request)
                return ProviderResult.success(self.provider_id, rows, request.as_of, raw={"symbol": request.symbol, "period": request.period, "records": len(rows), "fields": list(request.fields)})
            if request.category == DataCategory.COMPANY_FACTS:
                facts = self._company_facts_payload(client, request.symbol)
                return ProviderResult.success(self.provider_id, facts, request.as_of, raw={"symbol": request.symbol})
            if request.category == DataCategory.MARKET_CAP:
                market_cap = self._market_cap_payload(client, request.symbol, request.as_of)
                if market_cap is None:
                    return ProviderResult.failure(self.provider_id, f"No market cap for {request.symbol}")
                return ProviderResult.success(self.provider_id, market_cap, request.as_of, raw={"symbol": request.symbol})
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

    def _line_items_payload(self, client: FMPClient, request: DataRequest) -> List[Dict[str, Any]]:
        requested_items = [str(field).strip() for field in request.fields if str(field).strip()]
        if not requested_items:
            return []
        income_rows = client.income_statement(request.symbol, request.period, request.limit)
        balance_rows = client.get("balance-sheet-statement", symbol=request.symbol, period=request.period, limit=request.limit)
        cash_rows = client.cash_flow_statement(request.symbol, request.period, request.limit)
        balance_by_date = self._rows_by_date(balance_rows)
        cash_by_date = self._rows_by_date(cash_rows)

        rows: List[Dict[str, Any]] = []
        for income_row in income_rows:
            report_period = str(income_row.get("date") or "")
            if not report_period:
                continue
            balance_row = balance_by_date.get(report_period, balance_rows[0] if balance_rows else {})
            cash_row = cash_by_date.get(report_period, cash_rows[0] if cash_rows else {})
            record = {
                "ticker": request.symbol,
                "report_period": report_period,
                "period": str(request.period or "annual"),
                "currency": self._pick_first(income_row.get("reportedCurrency"), balance_row.get("reportedCurrency"), cash_row.get("reportedCurrency")),
            }
            for item in requested_items:
                value = self._line_item_value(item, income_row, balance_row, cash_row)
                if value is not None:
                    record[item] = value
            rows.append(record)
        return rows

    def _company_facts_payload(self, client: FMPClient, symbol: str) -> Dict[str, Any]:
        profile = client._first_dict(client.get("profile", symbol=symbol))
        latest_income = client.income_statement(symbol, limit=1)
        latest_key_metrics = client.key_metrics(symbol, limit=1)
        quote = client.quote(symbol)
        location_parts = [str(profile.get("city") or "").strip(), str(profile.get("state") or "").strip(), str(profile.get("country") or "").strip()]
        location = ", ".join(part for part in location_parts if part)
        latest_income_row = latest_income[0] if latest_income else {}
        latest_key_metrics_row = latest_key_metrics[0] if latest_key_metrics else {}
        return {
            "ticker": symbol,
            "name": profile.get("companyName"),
            "cik": profile.get("cik"),
            "industry": profile.get("industry"),
            "sector": profile.get("sector"),
            "description": profile.get("description"),
            "ceo": profile.get("ceo"),
            "country": profile.get("country"),
            "beta": profile.get("beta"),
            "price": self._pick_first(quote.get("price"), profile.get("price")),
            "range_52_week": profile.get("range"),
            "category": self._company_category(profile),
            "exchange": self._pick_first(profile.get("exchangeFullName"), profile.get("exchange")),
            "is_active": profile.get("isActivelyTrading"),
            "listing_date": profile.get("ipoDate"),
            "location": location,
            "market_cap": self._pick_first(profile.get("marketCap"), quote.get("marketCap"), latest_key_metrics_row.get("marketCap")),
            "number_of_employees": profile.get("fullTimeEmployees"),
            "website_url": profile.get("website"),
            "weighted_average_shares": self._pick_first(latest_income_row.get("weightedAverageShsOutDil"), latest_income_row.get("weightedAverageShsOut")),
        }

    def _market_cap_payload(self, client: FMPClient, symbol: str, as_of: Optional[Any]) -> Optional[float]:
        quote = client.quote(symbol)
        latest_key_metrics = client.key_metrics(symbol, limit=1)
        profile = client._first_dict(client.get("profile", symbol=symbol))
        latest_income = client.income_statement(symbol, limit=1)
        for value in [quote.get("marketCap"), (latest_key_metrics[0] if latest_key_metrics else {}).get("marketCap"), profile.get("marketCap")]:
            if value is not None:
                try:
                    numeric = float(value)
                    if numeric > 0:
                        return numeric
                except (TypeError, ValueError):
                    continue
        shares = self._pick_first((latest_income[0] if latest_income else {}).get("weightedAverageShsOutDil"), (latest_income[0] if latest_income else {}).get("weightedAverageShsOut"))
        try:
            price = float(quote.get("price"))
            shares_float = float(shares)
            if price > 0 and shares_float > 0:
                return price * shares_float
        except (TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _company_category(profile: Dict[str, Any]) -> str:
        if profile.get("isEtf"):
            return "etf"
        if profile.get("isFund"):
            return "fund"
        if profile.get("isAdr"):
            return "adr"
        return "equity"

    def _line_item_value(self, item: str, income_row: Dict[str, Any], balance_row: Dict[str, Any], cash_row: Dict[str, Any]) -> Any:
        direct_map = {
            "revenue": income_row.get("revenue"),
            "earnings_per_share": income_row.get("eps"),
            "net_income": income_row.get("netIncome"),
            "operating_income": income_row.get("operatingIncome"),
            "free_cash_flow": cash_row.get("freeCashFlow"),
            "operating_cash_flow": self._pick_first(cash_row.get("operatingCashFlow"), cash_row.get("netCashProvidedByOperatingActivities")),
            "capital_expenditure": cash_row.get("capitalExpenditure"),
            "cash_and_equivalents": balance_row.get("cashAndCashEquivalents"),
            "total_debt": balance_row.get("totalDebt"),
            "shareholders_equity": self._pick_first(balance_row.get("totalStockholdersEquity"), balance_row.get("totalEquity")),
            "outstanding_shares": self._pick_first(income_row.get("weightedAverageShsOutDil"), income_row.get("weightedAverageShsOut")),
            "ebit": income_row.get("ebit"),
            "ebitda": income_row.get("ebitda"),
            "research_and_development": income_row.get("researchAndDevelopmentExpenses"),
            "total_assets": balance_row.get("totalAssets"),
            "total_liabilities": balance_row.get("totalLiabilities"),
            "current_assets": balance_row.get("totalCurrentAssets"),
            "current_liabilities": balance_row.get("totalCurrentLiabilities"),
            "depreciation_and_amortization": self._pick_first(cash_row.get("depreciationAndAmortization"), income_row.get("depreciationAndAmortization")),
            "interest_expense": income_row.get("interestExpense"),
            "issuance_or_purchase_of_equity_shares": self._pick_first(cash_row.get("netCommonStockIssuance"), cash_row.get("commonStockRepurchased"), cash_row.get("commonStockIssuance")),
            "dividends_and_other_cash_distributions": self._pick_first(cash_row.get("netDividendsPaid"), cash_row.get("commonDividendsPaid")),
            "goodwill_and_intangible_assets": balance_row.get("goodwillAndIntangibleAssets"),
        }
        if item in direct_map:
            return direct_map[item]
        revenue = self._as_float(income_row.get("revenue"))
        if item == "gross_margin":
            return self._safe_ratio(income_row.get("grossProfit"), revenue)
        if item == "operating_margin":
            return self._safe_ratio(income_row.get("operatingIncome"), revenue)
        return None

    @staticmethod
    def _as_float(value: Any) -> Optional[float]:
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _safe_ratio(self, numerator: Any, denominator: Any) -> Optional[float]:
        num = self._as_float(numerator)
        den = self._as_float(denominator)
        if num is None or den in {None, 0.0}:
            return None
        return num / den

    def _financial_metrics_payload(self, client: FMPClient, request: DataRequest) -> List[Dict[str, Any]]:
        period = str(request.period or "annual").strip().lower()
        quote = client.quote(request.symbol)
        profile = client._first_dict(client.get("profile", symbol=request.symbol))
        key_metrics_rows = client.key_metrics(request.symbol, "annual" if period == "ttm" else request.period, request.limit)

        if period == "ttm":
            ratios_rows = client.ratios_ttm(request.symbol, request.limit)
            metrics = [self._normalize_financial_metric_row(request.symbol, period, ratios_rows[0] if ratios_rows else {}, key_metrics_rows[0] if key_metrics_rows else {}, {}, quote, profile, fallback_report_period=(request.as_of.isoformat() if request.as_of else ""))]
            return [row for row in metrics if row.get("report_period")]

        ratios_rows = client.ratios(request.symbol, request.period, request.limit)
        growth_rows = client.financial_growth(request.symbol, request.period, request.limit)
        key_metrics_by_date = self._rows_by_date(key_metrics_rows)
        growth_by_date = self._rows_by_date(growth_rows)

        metrics: List[Dict[str, Any]] = []
        for ratios_row in ratios_rows:
            report_period = str(ratios_row.get("date") or "")
            key_metrics_row = key_metrics_by_date.get(report_period, key_metrics_rows[0] if key_metrics_rows else {})
            growth_row = growth_by_date.get(report_period, growth_rows[0] if growth_rows else {})
            metrics.append(self._normalize_financial_metric_row(request.symbol, period, ratios_row, key_metrics_row, growth_row, quote, profile, fallback_report_period=report_period))
        return metrics

    @staticmethod
    def _rows_by_date(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        return {str(row.get("date") or ""): row for row in rows if row.get("date")}

    @staticmethod
    def _pick_first(*values: Any) -> Any:
        for value in values:
            if value is not None and value != "":
                return value
        return None

    def _normalize_financial_metric_row(
        self,
        symbol: str,
        period: str,
        ratios_row: Dict[str, Any],
        key_metrics_row: Dict[str, Any],
        growth_row: Dict[str, Any],
        quote: Dict[str, Any],
        profile: Dict[str, Any],
        *,
        fallback_report_period: str,
    ) -> Dict[str, Any]:
        report_period = str(self._pick_first(ratios_row.get("date"), key_metrics_row.get("date"), fallback_report_period))
        currency = self._pick_first(ratios_row.get("reportedCurrency"), key_metrics_row.get("reportedCurrency"), profile.get("currency"))
        return {
            "ticker": symbol,
            "report_period": report_period,
            "period": period,
            "currency": currency,
            "market_cap": self._pick_first(key_metrics_row.get("marketCap"), quote.get("marketCap"), profile.get("marketCap")),
            "enterprise_value": self._pick_first(key_metrics_row.get("enterpriseValue"), ratios_row.get("enterpriseValueTTM")),
            "price_to_earnings_ratio": self._pick_first(ratios_row.get("priceToEarningsRatio"), ratios_row.get("priceToEarningsRatioTTM")),
            "price_to_book_ratio": self._pick_first(ratios_row.get("priceToBookRatio"), ratios_row.get("priceToBookRatioTTM")),
            "price_to_sales_ratio": self._pick_first(ratios_row.get("priceToSalesRatio"), ratios_row.get("priceToSalesRatioTTM")),
            "enterprise_value_to_ebitda_ratio": self._pick_first(key_metrics_row.get("evToEBITDA"), ratios_row.get("enterpriseValueMultiple"), ratios_row.get("enterpriseValueMultipleTTM")),
            "enterprise_value_to_revenue_ratio": self._pick_first(key_metrics_row.get("evToSales"), ratios_row.get("enterpriseValueToRevenueRatio")),
            "free_cash_flow_yield": key_metrics_row.get("freeCashFlowYield"),
            "peg_ratio": self._pick_first(ratios_row.get("forwardPriceToEarningsGrowthRatio"), ratios_row.get("priceToEarningsGrowthRatio"), ratios_row.get("forwardPriceToEarningsGrowthRatioTTM"), ratios_row.get("priceToEarningsGrowthRatioTTM")),
            "gross_margin": self._pick_first(ratios_row.get("grossProfitMargin"), ratios_row.get("grossProfitMarginTTM")),
            "operating_margin": self._pick_first(ratios_row.get("operatingProfitMargin"), ratios_row.get("operatingProfitMarginTTM")),
            "net_margin": self._pick_first(ratios_row.get("netProfitMargin"), ratios_row.get("netProfitMarginTTM"), ratios_row.get("bottomLineProfitMargin"), ratios_row.get("bottomLineProfitMarginTTM")),
            "return_on_equity": key_metrics_row.get("returnOnEquity"),
            "return_on_assets": key_metrics_row.get("returnOnAssets"),
            "return_on_invested_capital": key_metrics_row.get("returnOnInvestedCapital"),
            "asset_turnover": self._pick_first(ratios_row.get("assetTurnover"), ratios_row.get("assetTurnoverTTM")),
            "inventory_turnover": self._pick_first(ratios_row.get("inventoryTurnover"), ratios_row.get("inventoryTurnoverTTM")),
            "receivables_turnover": self._pick_first(ratios_row.get("receivablesTurnover"), ratios_row.get("receivablesTurnoverTTM")),
            "days_sales_outstanding": key_metrics_row.get("daysOfSalesOutstanding"),
            "operating_cycle": key_metrics_row.get("operatingCycle"),
            "working_capital_turnover": self._pick_first(ratios_row.get("workingCapitalTurnoverRatio"), ratios_row.get("workingCapitalTurnoverRatioTTM")),
            "current_ratio": self._pick_first(ratios_row.get("currentRatio"), ratios_row.get("currentRatioTTM"), key_metrics_row.get("currentRatio")),
            "quick_ratio": self._pick_first(ratios_row.get("quickRatio"), ratios_row.get("quickRatioTTM")),
            "cash_ratio": self._pick_first(ratios_row.get("cashRatio"), ratios_row.get("cashRatioTTM")),
            "operating_cash_flow_ratio": self._pick_first(ratios_row.get("operatingCashFlowRatio"), ratios_row.get("operatingCashFlowRatioTTM")),
            "debt_to_equity": self._pick_first(ratios_row.get("debtToEquityRatio"), ratios_row.get("debtToEquityRatioTTM"), key_metrics_row.get("debtToEquity")),
            "debt_to_assets": self._pick_first(ratios_row.get("debtToAssetsRatio"), ratios_row.get("debtToAssetsRatioTTM")),
            "interest_coverage": self._pick_first(ratios_row.get("interestCoverageRatio"), ratios_row.get("interestCoverageRatioTTM")),
            "revenue_growth": growth_row.get("revenueGrowth"),
            "earnings_growth": growth_row.get("netIncomeGrowth"),
            "book_value_growth": growth_row.get("bookValueperShareGrowth"),
            "earnings_per_share_growth": self._pick_first(growth_row.get("epsgrowth"), growth_row.get("epsdilutedGrowth")),
            "free_cash_flow_growth": growth_row.get("freeCashFlowGrowth"),
            "operating_income_growth": growth_row.get("operatingIncomeGrowth"),
            "ebitda_growth": growth_row.get("ebitdaGrowth"),
            "payout_ratio": self._pick_first(ratios_row.get("dividendPayoutRatio"), ratios_row.get("dividendPayoutRatioTTM")),
            "earnings_per_share": self._pick_first(ratios_row.get("netIncomePerShare"), ratios_row.get("netIncomePerShareTTM")),
            "book_value_per_share": self._pick_first(ratios_row.get("bookValuePerShare"), ratios_row.get("bookValuePerShareTTM")),
            "free_cash_flow_per_share": self._pick_first(ratios_row.get("freeCashFlowPerShare"), ratios_row.get("freeCashFlowPerShareTTM")),
        }
