from providers.fmp.client import FMPClient
from providers.fmp.dcf import calculate_reverse_dcf, calculate_scenario_dcfs


def _format_money(value: float) -> str:
    if abs(value) >= 1_000_000_000:
        return f"${value / 1_000_000_000:,.2f}B"
    if abs(value) >= 1_000_000:
        return f"${value / 1_000_000:,.2f}M"
    return f"${value:,.2f}"


def main() -> None:
    symbol = "NVDA"
    client = FMPClient()

    print(f"--- FMP API data probe: {symbol} ---")
    print("Supported data map:")
    for name, description in client.supported_data.items():
        print(f"- {name}: {description}")

    print("\nEndpoint probe results:")
    for probe in client.probe_supported_data(symbol):
        if probe.ok:
            sample_fields = ", ".join(probe.fields[:12])
            print(f"- {probe.name}: OK, records={probe.records}, fields=[{sample_fields}]")
        else:
            print(f"- {probe.name}: FAILED, status={probe.status}, error={probe.error}")

    scenario_results = calculate_scenario_dcfs(client, symbol)
    base = scenario_results["base"]
    reverse_dcf = calculate_reverse_dcf(
        client,
        symbol,
        discount_rate=base.discount_rate,
        terminal_growth_rate=base.terminal_growth_rate,
    )
    fmp_dcf = client.fmp_discounted_cash_flow(symbol)

    print("\n--- Scenario DCF ---")
    print(f"Price: ${base.price:,.2f}")
    print(f"Base revenue: {_format_money(base.base_revenue or 0)}")
    print(f"Latest/normalized FCF: {_format_money(base.latest_free_cash_flow)} ({base.data_source})")
    print(f"Shares outstanding: {base.shares_outstanding / 1_000_000_000:,.2f}B")
    print("\nScenario | FCF margin | Discount | Terminal g | Value/share | Upside/downside")
    print("--- | ---: | ---: | ---: | ---: | ---:")
    labels = {"bear": "Bear", "base": "Base", "bull": "Bull"}
    for key in ["bear", "base", "bull"]:
        result = scenario_results[key]
        print(
            f"{labels[key]} | "
            f"{(result.fcf_margin or 0):.2%} | "
            f"{result.discount_rate:.2%} | "
            f"{result.terminal_growth_rate:.2%} | "
            f"${result.intrinsic_value_per_share:,.2f} | "
            f"{result.upside_pct:,.2f}%"
        )

    print("\nBase forecast revenue: " + ", ".join(_format_money(value) for value in (base.projected_revenues or [])))
    print("Base forecast FCF: " + ", ".join(_format_money(value) for value in base.projected_free_cash_flows))
    print("Base forecast FCF growth: " + ", ".join(f"{rate:.2%}" for rate in base.forecast_growth_rates))

    print("\n--- Reverse DCF ---")
    print(
        "Implied constant FCF growth for market price "
        f"({reverse_dcf.years} years, {reverse_dcf.discount_rate:.0%} discount, "
        f"{reverse_dcf.terminal_growth_rate:.0%} terminal growth): "
        f"{reverse_dcf.implied_growth_rate:.2%}"
    )
    print(f"Solved value/share: ${reverse_dcf.solved_intrinsic_value_per_share:,.2f}")

    print("\n--- FMP official DCF endpoint ---")
    if fmp_dcf:
        shown = {key: fmp_dcf.get(key) for key in list(fmp_dcf.keys())[:8]}
        print(shown)
    else:
        print("No FMP DCF payload returned.")


if __name__ == "__main__":
    main()