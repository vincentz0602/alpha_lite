from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, List, Optional


CONTRACT_MULTIPLIER = 100
DEFAULT_REPORT_PATH = Path(__file__).resolve().parent / "reports" / "pdd_call_butterfly_dte28.md"


@dataclass(frozen=True)
class CallQuote:
    strike: float
    last: float
    bid: float
    ask: float
    mid: float
    volume: float | None = None
    open_interest: int | None = None
    contract_symbol: str | None = None
    last_trade_date: str | None = None
    implied_volatility: float | None = None
    currency: str | None = None


@dataclass(frozen=True)
class ButterflyResult:
    lower: CallQuote
    middle: CallQuote
    upper: CallQuote
    width: float
    executable_debit: float
    mid_debit: float
    max_profit: float
    max_loss: float
    lower_breakeven: float
    upper_breakeven: float
    liquidity_score: float

    @property
    def strikes(self) -> tuple[float, float, float]:
        return (self.lower.strike, self.middle.strike, self.upper.strike)


PDD_DTE28_CALLS: List[CallQuote] = [
    CallQuote(75, 11.11, 7.55, 9.55, 8.55, 25, 25),
    CallQuote(90, 1.10, 1.05, 1.14, 1.095, 1158, 790),
    CallQuote(91, 1.70, 0.87, 0.98, 0.925, 178, 176),
    CallQuote(93, 0.84, 0.51, 0.82, 0.665, 8, 2),
    CallQuote(94, 0.54, 0.31, 0.75, 0.53, 3, 35),
    CallQuote(95, 0.50, 0.41, 0.60, 0.505, 65, 226),
    CallQuote(96, 0.80, 0.00, 0.57, 0.285, 2, 14),
    CallQuote(97, 0.13, 0.23, 0.40, 0.315, 3, 25),
    CallQuote(98, 0.32, 0.28, 0.65, 0.465, 22, 12),
    CallQuote(99, 3.15, 0.00, 0.81, 0.405, 2, 12),
    CallQuote(100, 0.26, 0.20, 0.36, 0.28, 311, 1258),
    CallQuote(101, 0.59, 0.18, 0.77, 0.475, 1, 6),
    CallQuote(102, 0.40, 0.00, 0.50, 0.25, 2, 104),
    CallQuote(103, 4.10, 0.00, 1.00, 0.50, 116, 108),
    CallQuote(104, 3.75, 0.00, 0.76, 0.38, 1, 3),
    CallQuote(105, 0.15, 0.10, 0.30, 0.20, 26, 3137),
    CallQuote(106, 0.33, 0.00, 0.52, 0.26, 12, 13),
    CallQuote(107, 2.13, 0.00, 0.86, 0.43, 11, 14),
    CallQuote(108, 0.20, 0.00, 0.68, 0.34, 2, 19),
    CallQuote(109, 1.08, 0.00, 0.53, 0.265, 15, 18),
    CallQuote(110, 0.12, 0.00, 0.15, 0.075, 1, 918),
    CallQuote(111, 0.17, 0.00, 0.66, 0.33, 1, 4),
    CallQuote(112, 0.59, 0.00, 0.66, 0.33, 1, 21),
    CallQuote(113, 0.58, 0.00, 0.65, 0.325, 1, 1),
    CallQuote(114, 0.08, 0.00, 0.63, 0.315, 15, 9),
    CallQuote(115, 0.12, 0.00, 0.84, 0.42, 2, 14),
    CallQuote(116, 0.67, 0.00, 0.63, 0.315, 3, 3),
    CallQuote(120, 0.32, 0.00, 0.32, 0.16, 3, 29),
    CallQuote(125, 0.05, 0.00, 0.60, 0.30, 4, 5),
    CallQuote(130, 0.27, 0.00, 0.47, 0.235, 3, 6),
    CallQuote(135, 0.14, 0.00, 0.43, 0.215, 90, 74),
    CallQuote(140, 0.04, 0.00, 0.09, 0.045, 20, 84),
    CallQuote(145, 0.09, 0.00, 0.77, 0.385, None, 81),
]


def fetch_yfinance_calls(symbol: str, expiration: str) -> List[CallQuote]:
    import yfinance as yf

    chain = yf.Ticker(symbol).option_chain(expiration)
    calls = chain.calls.copy()
    quotes: List[CallQuote] = []
    for row in calls.to_dict("records"):
        bid = float(row.get("bid") or 0.0)
        ask = float(row.get("ask") or 0.0)
        last = float(row.get("lastPrice") or 0.0)
        volume = none_if_missing(row.get("volume"))
        open_interest = none_if_missing(row.get("openInterest"))
        last_trade_date = row.get("lastTradeDate")
        if last_trade_date is not None:
            last_trade_date = str(last_trade_date)
        quotes.append(
            CallQuote(
                strike=float(row["strike"]),
                last=last,
                bid=bid,
                ask=ask,
                mid=(bid + ask) / 2,
                volume=None if volume is None else float(volume),
                open_interest=None if open_interest is None else int(open_interest),
                contract_symbol=row.get("contractSymbol"),
                last_trade_date=last_trade_date,
                implied_volatility=None if row.get("impliedVolatility") is None else float(row["impliedVolatility"]),
                currency=row.get("currency"),
            )
        )
    return quotes


def fetch_yfinance_last_price(symbol: str) -> float | None:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    try:
        fast_info = ticker.fast_info
        for key in ("last_price", "regular_market_price", "previous_close"):
            value = getattr(fast_info, key, None)
            if value is not None:
                return float(value)
    except Exception:
        pass

    history = ticker.history(period="5d")
    if history.empty:
        return None
    return float(history["Close"].dropna().iloc[-1])


def filter_quotes_by_underlying_price(
    quotes: Iterable[CallQuote],
    underlying_price: float | None,
    strike_window: float,
) -> List[CallQuote]:
    sorted_quotes = sorted(quotes, key=lambda quote: quote.strike)
    if underlying_price is None or strike_window <= 0:
        return sorted_quotes

    lower_bound = underlying_price - strike_window
    upper_bound = underlying_price + strike_window
    return [quote for quote in sorted_quotes if lower_bound <= quote.strike <= upper_bound]


def none_if_missing(value: object) -> object | None:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def enumerate_call_butterflies(quotes: Iterable[CallQuote]) -> List[ButterflyResult]:
    by_strike = {quote.strike: quote for quote in quotes}
    strikes = sorted(by_strike)
    results: List[ButterflyResult] = []

    for lower_strike in strikes:
        for middle_strike in strikes:
            upper_strike = 2 * middle_strike - lower_strike
            if lower_strike >= middle_strike or upper_strike not in by_strike:
                continue

            lower = by_strike[lower_strike]
            middle = by_strike[middle_strike]
            upper = by_strike[upper_strike]
            width = middle_strike - lower_strike
            executable_debit = lower.ask + upper.ask - 2 * middle.bid
            mid_debit = lower.mid + upper.mid - 2 * middle.mid
            min_profit = -executable_debit
            max_profit = width - executable_debit
            lower_breakeven = lower_strike + executable_debit
            upper_breakeven = upper_strike - executable_debit
            liquidity_score = sum(value or 0 for value in (lower.volume, middle.volume, upper.volume))

            results.append(
                ButterflyResult(
                    lower=lower,
                    middle=middle,
                    upper=upper,
                    width=width,
                    executable_debit=executable_debit,
                    mid_debit=mid_debit,
                    max_profit=max_profit,
                    max_loss=max(0.0, -min_profit),
                    lower_breakeven=lower_breakeven,
                    upper_breakeven=upper_breakeven,
                    liquidity_score=liquidity_score,
                )
            )

    return results


def filter_butterflies(
    results: Iterable[ButterflyResult],
    require_bid_on_all_legs: bool,
    min_open_interest: int,
    middle_reference_price: float | None,
    middle_window: float,
    middle_min: float | None,
    middle_max: float | None,
) -> List[ButterflyResult]:
    filtered: List[ButterflyResult] = []
    for item in results:
        quotes = (item.lower, item.middle, item.upper)
        if require_bid_on_all_legs and any(quote.bid <= 0 for quote in quotes):
            continue
        if min_open_interest and any((quote.open_interest or 0) < min_open_interest for quote in quotes):
            continue
        if middle_reference_price is not None and middle_window > 0:
            if abs(item.middle.strike - middle_reference_price) > middle_window:
                continue
        if middle_min is not None and item.middle.strike < middle_min:
            continue
        if middle_max is not None and item.middle.strike > middle_max:
            continue
        filtered.append(item)
    return filtered


def expiration_pnl(strategy: ButterflyResult, underlying_price: float) -> float:
    lower_payoff = max(underlying_price - strategy.lower.strike, 0.0)
    middle_payoff = max(underlying_price - strategy.middle.strike, 0.0)
    upper_payoff = max(underlying_price - strategy.upper.strike, 0.0)
    payoff = lower_payoff - 2 * middle_payoff + upper_payoff
    return payoff - strategy.executable_debit


def rank_butterflies(results: Iterable[ButterflyResult]) -> List[ButterflyResult]:
    return sorted(
        results,
        key=lambda item: (
            item.executable_debit < 0,
            item.max_profit / item.max_loss if item.max_loss else float("inf"),
            item.liquidity_score,
        ),
        reverse=True,
    )


def print_top_butterflies(
    results: List[ButterflyResult],
    symbol: str,
    expiration: str,
    dte: Optional[int],
    underlying_price: float | None,
    strike_window: float,
    middle_reference_price: float | None,
    middle_window: float,
    middle_min: float | None,
    middle_max: float | None,
    limit: int = 20,
) -> None:
    ranked = rank_butterflies(results)

    dte_text = "" if dte is None else f", DTE {dte}"
    price_text = "unknown" if underlying_price is None else f"{underlying_price:.2f}"
    window_text = "all strikes" if strike_window <= 0 else f"spot +/- {strike_window:.2f}"
    middle_ref_text = "unknown" if middle_reference_price is None else f"{middle_reference_price:.2f}"
    middle_window_text = "disabled" if middle_window <= 0 else f"reference +/- {middle_window:.2f}"
    middle_bounds = []
    if middle_min is not None:
        middle_bounds.append(f"min {middle_min:.2f}")
    if middle_max is not None:
        middle_bounds.append(f"max {middle_max:.2f}")
    print(f"{symbol} call butterfly candidates, expiration {expiration}{dte_text}")
    print(f"Underlying price: {price_text}; analyzed strike range: {window_text}")
    print(f"Middle strike filter: reference {middle_ref_text}, {middle_window_text}{'; ' + ', '.join(middle_bounds) if middle_bounds else ''}")
    print("Pricing: buy lower/upper at ask, sell 2x middle at bid. Amounts are per share; multiply by 100 per contract spread.")
    print()
    print(
        f"{'strikes':>18} {'width':>6} {'debit':>8} {'mid':>8} {'max_profit':>11} "
        f"{'max_loss':>9} {'BE_low':>8} {'BE_high':>8} {'liq':>8}"
    )
    for item in ranked[:limit]:
        print(
            f"{str(item.strikes):>18} {item.width:6.2f} {item.executable_debit:8.3f} {item.mid_debit:8.3f} "
            f"{item.max_profit:11.3f} {item.max_loss:9.3f} {item.lower_breakeven:8.3f} "
            f"{item.upper_breakeven:8.3f} {item.liquidity_score:8.0f}"
        )


def quote_row(role: str, quantity: int, quote: CallQuote) -> str:
    volume = "" if quote.volume is None else f"{quote.volume:.0f}"
    open_interest = "" if quote.open_interest is None else str(quote.open_interest)
    return (
        f"| {role} | {quantity:+d} | {quote.strike:.2f} | {quote.last:.3f} | {quote.bid:.3f} | "
        f"{quote.ask:.3f} | {quote.mid:.3f} | {volume} | {open_interest} |"
    )


def payoff_lines(strategy: ButterflyResult) -> List[str]:
    prices = [strategy.lower.strike - strategy.width, strategy.lower.strike, strategy.lower_breakeven]
    prices.extend([strategy.middle.strike, strategy.upper_breakeven, strategy.upper.strike, strategy.upper.strike + strategy.width])
    normalized_prices = sorted({round(price, 3) for price in prices})
    lines = ["| Underlying at expiration | PnL/share | PnL/spread |", "| ---: | ---: | ---: |"]
    for price in normalized_prices:
        pnl = expiration_pnl(strategy, price)
        lines.append(f"| {price:.3f} | {pnl:.3f} | {pnl * CONTRACT_MULTIPLIER:.2f} |")
    return lines


def option_chain_lines(quotes: Iterable[CallQuote]) -> List[str]:
    lines = [
        "| Contract | Strike | Last | Bid | Ask | Mid | Volume | Open Interest | IV | Last Trade | Currency |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for quote in sorted(quotes, key=lambda item: item.strike):
        volume = "" if quote.volume is None else f"{quote.volume:.0f}"
        open_interest = "" if quote.open_interest is None else str(quote.open_interest)
        implied_volatility = "" if quote.implied_volatility is None else f"{quote.implied_volatility:.4f}"
        lines.append(
            f"| {quote.contract_symbol or ''} | {quote.strike:.2f} | {quote.last:.3f} | {quote.bid:.3f} | "
            f"{quote.ask:.3f} | {quote.mid:.3f} | {volume} | {open_interest} | {implied_volatility} | "
            f"{quote.last_trade_date or ''} | {quote.currency or ''} |"
        )
    return lines


def build_report(
    symbol: str,
    expiration: str,
    dte: Optional[int],
    underlying_price: float | None,
    strike_window: float,
    middle_reference_price: float | None,
    middle_window: float,
    middle_min: float | None,
    middle_max: float | None,
    quotes: List[CallQuote],
    analyzed_quotes: List[CallQuote],
    results: List[ButterflyResult],
    limit: int,
    allow_zero_bid: bool,
    min_open_interest: int,
    data_source: str,
    refreshed_at: str,
) -> str:
    ranked = rank_butterflies(results)
    shown = ranked if limit == 0 else ranked[:limit]
    lines = [
        f"# {symbol} Call Butterfly Report",
        "",
        f"- Symbol: `{symbol}`",
        f"- Expiration: `{expiration}`",
        f"- DTE: `{'' if dte is None else dte}`",
        f"- Underlying price: `{'' if underlying_price is None else f'{underlying_price:.2f}'}`",
        f"- Strike window: `{'all strikes' if strike_window <= 0 else f'spot +/- {strike_window:.2f}'}`",
        f"- Middle strike reference: `{'' if middle_reference_price is None else f'{middle_reference_price:.2f}'}`",
        f"- Middle strike window: `{'disabled' if middle_window <= 0 else f'reference +/- {middle_window:.2f}'}`",
        f"- Middle strike bounds: `min={'' if middle_min is None else f'{middle_min:.2f}'}, max={'' if middle_max is None else f'{middle_max:.2f}'}`",
        f"- Refreshed call strikes: `{len(quotes)}`",
        f"- Analyzed call strikes: `{len(analyzed_quotes)}`",
        f"- Data source: `{data_source}`",
        f"- Refreshed at: `{refreshed_at}`",
        "- Strategy: `+1 lower call / -2 middle calls / +1 upper call`",
        "- Executable pricing: buy lower/upper at `ask`, sell 2x middle at `bid`.",
        "- Amounts are per share unless marked as per spread; multiply by `100` for one listed option spread.",
        f"- Filters: allow_zero_bid=`{allow_zero_bid}`, min_open_interest=`{min_open_interest}`",
        "",
        "## Refreshed Call Chain",
        "",
    ]
    lines.extend(option_chain_lines(quotes))
    if len(analyzed_quotes) != len(quotes):
        lines.extend([
            "",
            "## Analyzed Call Chain",
            "",
            "These are the strikes kept after applying the current-price strike window.",
            "",
        ])
        lines.extend(option_chain_lines(analyzed_quotes))
    lines.extend([
        "",
        "## Candidate Summary",
        "",
        "| Rank | Strikes | B Strike | B Dist | Width | Debit | Mid Debit | Max Profit | Max Loss | Lower BE | Upper BE | Liquidity |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for rank, item in enumerate(shown, start=1):
        middle_distance = "" if middle_reference_price is None else f"{item.middle.strike - middle_reference_price:.2f}"
        lines.append(
            f"| {rank} | {item.strikes} | {item.middle.strike:.2f} | {middle_distance} | {item.width:.2f} | {item.executable_debit:.3f} | "
            f"{item.mid_debit:.3f} | {item.max_profit:.3f} | {item.max_loss:.3f} | "
            f"{item.lower_breakeven:.3f} | {item.upper_breakeven:.3f} | {item.liquidity_score:.0f} |"
        )

    lines.extend(["", "## Combination Details"])
    for rank, item in enumerate(shown, start=1):
        lines.extend(
            [
                "",
                f"### {rank}. Strikes {item.strikes}",
                "",
                f"- Width: `{item.width:.2f}`",
                f"- Executable debit: `{item.executable_debit:.3f}` per share, `{item.executable_debit * CONTRACT_MULTIPLIER:.2f}` per spread",
                f"- Mid debit reference: `{item.mid_debit:.3f}` per share",
                f"- Max profit: `{item.max_profit:.3f}` per share, `{item.max_profit * CONTRACT_MULTIPLIER:.2f}` per spread",
                f"- Max loss: `{item.max_loss:.3f}` per share, `{item.max_loss * CONTRACT_MULTIPLIER:.2f}` per spread",
                f"- Breakevens: `{item.lower_breakeven:.3f}` / `{item.upper_breakeven:.3f}`",
                "",
                "| Leg | Qty | Strike | Last | Bid | Ask | Mid | Volume | Open Interest |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                quote_row("Buy lower call", 1, item.lower),
                quote_row("Sell middle call", -2, item.middle),
                quote_row("Buy upper call", 1, item.upper),
                "",
                "| Combo price component | Formula | Value/share | Value/spread |",
                "| --- | --- | ---: | ---: |",
                f"| Lower ask | `{item.lower.ask:.3f}` | {item.lower.ask:.3f} | {item.lower.ask * CONTRACT_MULTIPLIER:.2f} |",
                f"| Middle bid credit | `-2 * {item.middle.bid:.3f}` | {-2 * item.middle.bid:.3f} | {-2 * item.middle.bid * CONTRACT_MULTIPLIER:.2f} |",
                f"| Upper ask | `{item.upper.ask:.3f}` | {item.upper.ask:.3f} | {item.upper.ask * CONTRACT_MULTIPLIER:.2f} |",
                f"| Net executable debit | `lower ask + upper ask - 2 * middle bid` | {item.executable_debit:.3f} | {item.executable_debit * CONTRACT_MULTIPLIER:.2f} |",
                "",
                "Expiration payoff sample:",
                "",
            ]
        )
        lines.extend(payoff_lines(item))

    lines.append("")
    return "\n".join(lines)


def write_report(
    path: Path,
    symbol: str,
    expiration: str,
    dte: Optional[int],
    underlying_price: float | None,
    strike_window: float,
    middle_reference_price: float | None,
    middle_window: float,
    middle_min: float | None,
    middle_max: float | None,
    quotes: List[CallQuote],
    analyzed_quotes: List[CallQuote],
    results: List[ButterflyResult],
    limit: int,
    allow_zero_bid: bool,
    min_open_interest: int,
    data_source: str,
    refreshed_at: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        build_report(
            symbol=symbol,
            expiration=expiration,
            dte=dte,
            underlying_price=underlying_price,
            strike_window=strike_window,
            middle_reference_price=middle_reference_price,
            middle_window=middle_window,
            middle_min=middle_min,
            middle_max=middle_max,
            quotes=quotes,
            analyzed_quotes=analyzed_quotes,
            results=results,
            limit=limit,
            allow_zero_bid=allow_zero_bid,
            min_open_interest=min_open_interest,
            data_source=data_source,
            refreshed_at=refreshed_at,
        ),
        encoding="utf-8",
    )


def print_payoff_table(strategy: ButterflyResult, symbol: str) -> None:
    prices = [strategy.lower.strike - strategy.width, strategy.lower.strike, strategy.lower_breakeven]
    prices.extend([strategy.middle.strike, strategy.upper_breakeven, strategy.upper.strike, strategy.upper.strike + strategy.width])
    normalized_prices = sorted({round(price, 3) for price in prices})

    print()
    print(f"Payoff sample for {strategy.strikes}, executable debit {strategy.executable_debit:.3f}")
    print(f"{symbol + '_at_exp':>10} {'pnl/share':>10} {'pnl/spread':>12}")
    for price in normalized_prices:
        pnl = expiration_pnl(strategy, price)
        print(f"{price:10.3f} {pnl:10.3f} {pnl * CONTRACT_MULTIPLIER:12.2f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Enumerate PDD DTE 28 long call butterfly candidates.")
    parser.add_argument("--symbol", default="PDD", help="Underlying symbol to fetch from yfinance.")
    parser.add_argument("--expiration", default="2026-06-26", help="Option expiration date to analyze.")
    parser.add_argument("--use-snapshot", action="store_true", help="Use the embedded PDD snapshot instead of refreshing yfinance.")
    parser.add_argument("--strike-window", type=float, default=30.0, help="Analyze legs within underlying price +/- this amount. Use 0 for all strikes.")
    parser.add_argument("--target-price", type=float, default=None, help="Reference price for the sold middle strike. Defaults to current underlying price.")
    parser.add_argument("--middle-window", type=float, default=10.0, help="Keep middle strike within target/current price +/- this amount. Use 0 to disable.")
    parser.add_argument("--middle-min", type=float, default=None, help="Minimum allowed sold middle strike.")
    parser.add_argument("--middle-max", type=float, default=None, help="Maximum allowed sold middle strike.")
    parser.add_argument("--limit", type=int, default=20, help="Number of candidates to print. Use 0 for all.")
    parser.add_argument("--allow-zero-bid", action="store_true", help="Include spreads where one or more legs have bid=0.")
    parser.add_argument("--min-open-interest", type=int, default=1, help="Minimum open interest required on each leg.")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH, help="Markdown report output path.")
    args = parser.parse_args()

    refreshed_at = datetime.now().astimezone().isoformat(timespec="seconds")
    data_source = "embedded snapshot"
    quotes = PDD_DTE28_CALLS
    underlying_price: float | None = None
    if not args.use_snapshot:
        try:
            quotes = fetch_yfinance_calls(args.symbol, args.expiration)
            underlying_price = fetch_yfinance_last_price(args.symbol)
            data_source = "yfinance"
        except Exception as error:
            print(f"Failed to refresh yfinance data, using embedded snapshot: {error}")

    try:
        dte = (datetime.strptime(args.expiration, "%Y-%m-%d").date() - date.today()).days
    except ValueError:
        dte = None

    analyzed_quotes = filter_quotes_by_underlying_price(quotes, underlying_price, args.strike_window)
    results = enumerate_call_butterflies(analyzed_quotes)
    middle_reference_price = args.target_price if args.target_price is not None else underlying_price
    filtered = filter_butterflies(
        results,
        require_bid_on_all_legs=not args.allow_zero_bid,
        min_open_interest=args.min_open_interest,
        middle_reference_price=middle_reference_price,
        middle_window=args.middle_window,
        middle_min=args.middle_min,
        middle_max=args.middle_max,
    )
    limit = len(filtered) if args.limit == 0 else args.limit
    print_top_butterflies(
        filtered,
        symbol=args.symbol,
        expiration=args.expiration,
        dte=dte,
        underlying_price=underlying_price,
        strike_window=args.strike_window,
        middle_reference_price=middle_reference_price,
        middle_window=args.middle_window,
        middle_min=args.middle_min,
        middle_max=args.middle_max,
        limit=limit,
    )
    if not filtered:
        print("No butterflies matched the filters. Try increasing --strike-window/--middle-window, setting --target-price, using --allow-zero-bid, or lowering --min-open-interest.")
        return
    write_report(
        args.report,
        symbol=args.symbol,
        expiration=args.expiration,
        dte=dte,
        underlying_price=underlying_price,
        strike_window=args.strike_window,
        middle_reference_price=middle_reference_price,
        middle_window=args.middle_window,
        middle_min=args.middle_min,
        middle_max=args.middle_max,
        quotes=quotes,
        analyzed_quotes=analyzed_quotes,
        results=filtered,
        limit=args.limit,
        allow_zero_bid=args.allow_zero_bid,
        min_open_interest=args.min_open_interest,
        data_source=data_source,
        refreshed_at=refreshed_at,
    )
    print()
    print(f"Report written: {args.report}")
    best = rank_butterflies(filtered)[0]
    print_payoff_table(best, args.symbol)


if __name__ == "__main__":
    main()