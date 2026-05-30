from dataclasses import dataclass
from typing import Dict, List, Optional

from providers.fmp.client import FMPClient


@dataclass
class DCFScenario:
    name: str
    revenue_multiplier: float
    fcf_margin_adjustment: float
    discount_rate: float
    terminal_growth_rate: float


@dataclass
class DCFResult:
    symbol: str
    price: float
    shares_outstanding: float
    latest_free_cash_flow: float
    discount_rate: float
    terminal_growth_rate: float
    forecast_growth_rates: List[float]
    projected_free_cash_flows: List[float]
    present_value_cash_flows: float
    terminal_value: float
    present_value_terminal: float
    equity_value: float
    intrinsic_value_per_share: float
    upside_pct: float
    scenario_name: str = "custom"
    base_revenue: Optional[float] = None
    fcf_margin: Optional[float] = None
    projected_revenues: Optional[List[float]] = None
    data_source: str = "cash_flow_statement"


@dataclass
class ReverseDCFResult:
    symbol: str
    price: float
    implied_growth_rate: float
    discount_rate: float
    terminal_growth_rate: float
    years: int
    target_equity_value: float
    solved_intrinsic_value_per_share: float


DEFAULT_SCENARIOS = [
    DCFScenario("bear", revenue_multiplier=0.85, fcf_margin_adjustment=-0.05, discount_rate=0.11, terminal_growth_rate=0.02),
    DCFScenario("base", revenue_multiplier=1.00, fcf_margin_adjustment=0.00, discount_rate=0.09, terminal_growth_rate=0.04),
    DCFScenario("bull", revenue_multiplier=1.10, fcf_margin_adjustment=0.03, discount_rate=0.085, terminal_growth_rate=0.045),
]


def calculate_dcf(
    client: FMPClient,
    symbol: str,
    discount_rate: float = 0.10,
    terminal_growth_rate: float = 0.03,
    years: int = 5,
    growth_rates: Optional[List[float]] = None,
) -> DCFResult:
    if growth_rates:
        quote = client.quote(symbol)
        cash_flows = client.cash_flow_statement(symbol, limit=max(years, 5))
        price = _require_positive_float(quote, "price")
        shares = _shares_outstanding(quote)
        latest_fcf = _latest_free_cash_flow(cash_flows)
        return _build_result(
            symbol=symbol,
            scenario_name="custom",
            price=price,
            shares=shares,
            latest_fcf=latest_fcf,
            projected_fcfs=_project_free_cash_flows(latest_fcf, growth_rates),
            discount_rate=discount_rate,
            terminal_growth_rate=terminal_growth_rate,
            growth_rates=growth_rates,
        )

    scenario = DCFScenario(
        "base",
        revenue_multiplier=1.0,
        fcf_margin_adjustment=0.0,
        discount_rate=discount_rate,
        terminal_growth_rate=terminal_growth_rate,
    )
    return calculate_scenario_dcfs(client, symbol, [scenario], years=years)[scenario.name]


def calculate_scenario_dcfs(
    client: FMPClient,
    symbol: str,
    scenarios: Optional[List[DCFScenario]] = None,
    years: int = 5,
) -> Dict[str, DCFResult]:
    quote = client.quote(symbol)
    income_rows = client.income_statement(symbol, limit=max(years, 5))
    estimates = client.analyst_estimates(symbol, limit=max(years + 3, 8))
    latest_fcf, data_source = _normalized_free_cash_flow(client, symbol)

    price = _require_positive_float(quote, "price")
    shares = _shares_outstanding(quote, income_rows)
    base_revenue = _latest_revenue(income_rows)
    base_year = _latest_fiscal_year(income_rows)
    base_margin = latest_fcf / base_revenue
    future_revenues = _future_revenue_estimates(estimates, base_year, years)

    results = {}
    for scenario in scenarios or DEFAULT_SCENARIOS:
        fcf_margin = max(base_margin + scenario.fcf_margin_adjustment, 0.01)
        projected_revenues = [revenue * scenario.revenue_multiplier for revenue in future_revenues]
        projected_fcfs = [revenue * fcf_margin for revenue in projected_revenues]
        growth_rates = _growth_rates_from_values(latest_fcf, projected_fcfs)
        results[scenario.name] = _build_result(
            symbol=symbol,
            scenario_name=scenario.name,
            price=price,
            shares=shares,
            latest_fcf=latest_fcf,
            projected_fcfs=projected_fcfs,
            discount_rate=scenario.discount_rate,
            terminal_growth_rate=scenario.terminal_growth_rate,
            growth_rates=growth_rates,
            base_revenue=base_revenue,
            fcf_margin=fcf_margin,
            projected_revenues=projected_revenues,
            data_source=data_source,
        )
    return results


def calculate_reverse_dcf(
    client: FMPClient,
    symbol: str,
    discount_rate: float = 0.10,
    terminal_growth_rate: float = 0.03,
    years: int = 5,
    lower_bound: float = -0.50,
    upper_bound: float = 0.80,
    iterations: int = 100,
) -> ReverseDCFResult:
    quote = client.quote(symbol)
    price = _require_positive_float(quote, "price")
    shares = _shares_outstanding(quote, client.income_statement(symbol, limit=1))
    latest_fcf, _ = _normalized_free_cash_flow(client, symbol)
    target_equity_value = price * shares

    low = lower_bound
    high = upper_bound
    for _ in range(iterations):
        mid = (low + high) / 2
        equity_value = _equity_value_from_constant_growth(
            latest_fcf,
            mid,
            discount_rate,
            terminal_growth_rate,
            years,
        )
        if equity_value < target_equity_value:
            low = mid
        else:
            high = mid

    implied_growth = (low + high) / 2
    solved_value = _equity_value_from_constant_growth(
        latest_fcf,
        implied_growth,
        discount_rate,
        terminal_growth_rate,
        years,
    ) / shares

    return ReverseDCFResult(
        symbol=symbol,
        price=price,
        implied_growth_rate=implied_growth,
        discount_rate=discount_rate,
        terminal_growth_rate=terminal_growth_rate,
        years=years,
        target_equity_value=target_equity_value,
        solved_intrinsic_value_per_share=solved_value,
    )


def _build_result(
    symbol: str,
    scenario_name: str,
    price: float,
    shares: float,
    latest_fcf: float,
    projected_fcfs: List[float],
    discount_rate: float,
    terminal_growth_rate: float,
    growth_rates: List[float],
    base_revenue: Optional[float] = None,
    fcf_margin: Optional[float] = None,
    projected_revenues: Optional[List[float]] = None,
    data_source: str = "cash_flow_statement",
) -> DCFResult:
    years = len(projected_fcfs)
    pv_fcfs = sum(fcf / ((1 + discount_rate) ** year) for year, fcf in enumerate(projected_fcfs, start=1))
    terminal_value = projected_fcfs[-1] * (1 + terminal_growth_rate) / (discount_rate - terminal_growth_rate)
    pv_terminal = terminal_value / ((1 + discount_rate) ** years)
    equity_value = pv_fcfs + pv_terminal
    intrinsic_value = equity_value / shares

    return DCFResult(
        symbol=symbol,
        price=price,
        shares_outstanding=shares,
        latest_free_cash_flow=latest_fcf,
        discount_rate=discount_rate,
        terminal_growth_rate=terminal_growth_rate,
        forecast_growth_rates=growth_rates,
        projected_free_cash_flows=projected_fcfs,
        present_value_cash_flows=pv_fcfs,
        terminal_value=terminal_value,
        present_value_terminal=pv_terminal,
        equity_value=equity_value,
        intrinsic_value_per_share=intrinsic_value,
        upside_pct=(intrinsic_value / price - 1) * 100,
        scenario_name=scenario_name,
        base_revenue=base_revenue,
        fcf_margin=fcf_margin,
        projected_revenues=projected_revenues,
        data_source=data_source,
    )


def _normalized_free_cash_flow(client: FMPClient, symbol: str) -> tuple[float, str]:
    try:
        return _latest_free_cash_flow(client.cash_flow_statement(symbol, limit=5)), "cash_flow_statement"
    except Exception:
        metrics = client.key_metrics(symbol, limit=5)
        for row in metrics:
            enterprise_value = row.get("enterpriseValue")
            ev_to_fcf = row.get("evToFreeCashFlow")
            if enterprise_value is not None and ev_to_fcf is not None and float(ev_to_fcf) > 0:
                return float(enterprise_value) / float(ev_to_fcf), "key_metrics.evToFreeCashFlow"

            market_cap = row.get("marketCap")
            fcf_yield = row.get("freeCashFlowYield")
            if market_cap is not None and fcf_yield is not None and float(fcf_yield) > 0:
                return float(market_cap) * float(fcf_yield), "key_metrics.freeCashFlowYield"
    raise ValueError("Unable to derive free cash flow from cash-flow statement or key metrics.")


def _latest_free_cash_flow(cash_flows: List[Dict[str, object]]) -> float:
    for row in cash_flows:
        fcf = row.get("freeCashFlow")
        if fcf is not None:
            value = float(fcf)
            if value > 0:
                return value

        operating_cash_flow = row.get("netCashProvidedByOperatingActivities")
        capex = row.get("capitalExpenditure")
        if operating_cash_flow is not None and capex is not None:
            value = float(operating_cash_flow) + float(capex)
            if value > 0:
                return value
    raise ValueError("No positive free cash flow found in FMP cash-flow statement data.")


def _derive_growth_rates(cash_flows: List[Dict[str, object]], estimates: List[Dict[str, object]], years: int) -> List[float]:
    estimate_growth = _growth_from_analyst_estimates(estimates, years)
    if estimate_growth:
        return estimate_growth

    historical_fcfs = []
    for row in cash_flows:
        value = row.get("freeCashFlow")
        if value is not None and float(value) > 0:
            historical_fcfs.append(float(value))

    growths = []
    for current, previous in zip(historical_fcfs, historical_fcfs[1:]):
        if previous > 0:
            growths.append((current / previous) - 1)

    average_growth = sum(growths) / len(growths) if growths else 0.08
    normalized = max(min(average_growth, 0.35), -0.10)
    return [normalized * (0.85 ** index) for index in range(years)]


def _growth_from_analyst_estimates(estimates: List[Dict[str, object]], years: int) -> List[float]:
    revenue_key = _first_available_key(estimates, ["revenueAvg", "estimatedRevenueAvg"])
    if not revenue_key:
        return []

    ordered = sorted(
        [row for row in estimates if row.get(revenue_key) not in (None, 0)],
        key=lambda row: str(row.get("date", "")),
    )
    growth_rates = []
    for previous, current in zip(ordered, ordered[1:]):
        previous_revenue = float(previous[revenue_key])
        current_revenue = float(current[revenue_key])
        if previous_revenue > 0:
            growth_rates.append(max(min(current_revenue / previous_revenue - 1, 0.45), -0.20))

    if not growth_rates:
        return []

    while len(growth_rates) < years:
        growth_rates.append(growth_rates[-1] * 0.85)
    return growth_rates[:years]


def _latest_revenue(income_rows: List[Dict[str, object]]) -> float:
    for row in income_rows:
        revenue = row.get("revenue")
        if revenue is not None and float(revenue) > 0:
            return float(revenue)
    raise ValueError("No positive revenue found in FMP income statement data.")


def _latest_fiscal_year(income_rows: List[Dict[str, object]]) -> int:
    for row in income_rows:
        fiscal_year = row.get("fiscalYear") or str(row.get("date", ""))[:4]
        if fiscal_year:
            return int(fiscal_year)
    raise ValueError("No fiscal year found in FMP income statement data.")


def _future_revenue_estimates(estimates: List[Dict[str, object]], base_year: int, years: int) -> List[float]:
    revenue_key = _first_available_key(estimates, ["revenueAvg", "estimatedRevenueAvg"])
    if not revenue_key:
        raise ValueError("No revenue average field found in FMP analyst estimates.")

    future_rows = []
    for row in estimates:
        fiscal_year = _row_year(row)
        revenue = row.get(revenue_key)
        if fiscal_year and fiscal_year > base_year and revenue is not None and float(revenue) > 0:
            future_rows.append((fiscal_year, float(revenue)))

    future_revenues = [revenue for _, revenue in sorted(future_rows)[:years]]
    if not future_revenues:
        raise ValueError("No future revenue estimates found after the latest reported fiscal year.")

    while len(future_revenues) < years:
        future_revenues.append(future_revenues[-1] * 1.08)
    return future_revenues[:years]


def _row_year(row: Dict[str, object]) -> Optional[int]:
    value = row.get("fiscalYear") or row.get("date")
    if value is None:
        return None
    return int(str(value)[:4])


def _growth_rates_from_values(latest_fcf: float, projected_fcfs: List[float]) -> List[float]:
    growth_rates = []
    previous = latest_fcf
    for fcf in projected_fcfs:
        growth_rates.append(fcf / previous - 1)
        previous = fcf
    return growth_rates


def _first_available_key(rows: List[Dict[str, object]], candidates: List[str]) -> Optional[str]:
    for key in candidates:
        if any(row.get(key) not in (None, 0) for row in rows):
            return key
    return None


def _project_free_cash_flows(latest_fcf: float, growth_rates: List[float]) -> List[float]:
    projected = []
    current_fcf = latest_fcf
    for growth_rate in growth_rates:
        current_fcf *= 1 + growth_rate
        projected.append(current_fcf)
    return projected


def _equity_value_from_constant_growth(
    latest_fcf: float,
    growth_rate: float,
    discount_rate: float,
    terminal_growth_rate: float,
    years: int,
) -> float:
    growth_rates = [growth_rate] * years
    projected_fcfs = _project_free_cash_flows(latest_fcf, growth_rates)
    pv_fcfs = sum(fcf / ((1 + discount_rate) ** year) for year, fcf in enumerate(projected_fcfs, start=1))
    terminal_value = projected_fcfs[-1] * (1 + terminal_growth_rate) / (discount_rate - terminal_growth_rate)
    return pv_fcfs + terminal_value / ((1 + discount_rate) ** years)


def _shares_outstanding(quote: Dict[str, object], income_rows: Optional[List[Dict[str, object]]] = None) -> float:
    shares = quote.get("sharesOutstanding")
    if shares is not None and float(shares) > 0:
        return float(shares)

    for row in income_rows or []:
        diluted_shares = row.get("weightedAverageShsOutDil") or row.get("weightedAverageShsOut")
        if diluted_shares is not None and float(diluted_shares) > 0:
            return float(diluted_shares)

    market_cap = _require_positive_float(quote, "marketCap")
    price = _require_positive_float(quote, "price")
    return market_cap / price


def _require_positive_float(row: Dict[str, object], key: str) -> float:
    value = row.get(key)
    if value is None or float(value) <= 0:
        raise ValueError(f"FMP quote field {key!r} is missing or not positive.")
    return float(value)