# Butterfly Option Calculator

This folder contains a first-pass call butterfly calculator for the PDD option chain pulled from Yahoo Finance through `yfinance`.

Current snapshot:

- Symbol: `PDD`
- Expiration: `2026-06-26`
- DTE: `28`
- Strategy: long call butterfly, `+1 lower call / -2 middle calls / +1 upper call`
- Pricing: conservative executable estimate, buy legs at `ask` and sell legs at `bid`; `mid` is shown as reference only.

Run:

```powershell
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py
```

The script writes a Markdown report to:

```text
abitrage/reports/pdd_call_butterfly_dte28.md
```

Each report section lists the refreshed call chain, then the three option legs and their `last`, `bid`, `ask`, `mid`, volume, and open interest, plus the combination net price and expiration payoff sample.
By default the script refreshes PDD calls from `yfinance` before writing the report. Use `--use-snapshot` only when you want the embedded static data.
Candidate butterflies are generated from strikes around the current underlying price. The default leg range is spot +/- `30`; use `--strike-window` to widen or narrow it.
The sold middle strike is filtered separately because it is the max-profit point. By default B must be within current price +/- `10`; use `--target-price`, `--middle-window`, `--middle-min`, or `--middle-max` to express your short-term price view.

Useful variants:

```powershell
# Print every candidate that passes the default liquidity filter.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --limit 0

# Include stale/illiquid legs with bid=0.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --allow-zero-bid

# Analyze a wider spot-centered strike range.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --strike-window 30

# Disable the spot-centered strike filter and analyze all strikes.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --strike-window 0

# Aim the sold middle strike around a custom target instead of current price.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --target-price 88 --middle-window 5

# Forbid B above a specific level.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --middle-max 92

# Write to a custom report path.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --report abitrage/reports/custom_report.md

# Use the embedded static snapshot instead of refreshing yfinance.
c:/Users/71551/code/.venv/Scripts/python.exe abitrage/butterfly_calculator.py --use-snapshot
```

Key formulas:

```text
debit = lower_ask + upper_ask - 2 * middle_bid
max_profit = strike_width - debit
max_loss = max(debit, 0)
lower_breakeven = lower_strike + debit
upper_breakeven = upper_strike - debit
expiration_pnl = max(S-K1,0) - 2*max(S-K2,0) + max(S-K3,0) - debit
```

Amounts printed by the script are per share. Multiply by `100` for one listed option spread.
