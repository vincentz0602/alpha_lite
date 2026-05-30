# Alpha Lite Memory Index

This directory stores repo-local memory for durable project standards, conventions, and implementation notes. Use this index only as a navigation map; domain-specific rules live in each subdirectory.

## Directory Map

| Directory | Purpose | Read When |
| --- | --- | --- |
| `provider/` | Provider adapter standards and provider API docs. | Working on provider adapters, data categories, FMP/Tushare fields, valuation inputs, cache rules, or provider calls from apps. |
| `portfolio/` | Portfolio domain standards, including transaction ledger and cost-method rules. | Working on buy/sell recording, average cost, realized PnL, position reconstruction, and portfolio workflows. |
| `plans/` | Architecture and implementation plans for larger Alpha Lite changes. | Discussing or sequencing multi-step redesign work before implementation. |

## Current Files

| File | Summary |
| --- | --- |
| [provider/adapter_standard.md](provider/adapter_standard.md) | Provider adapter coding standard and app-facing usage rules. |
| [provider/fmp_api_doc.md](provider/fmp_api_doc.md) | FMP endpoint, field, and derived valuation baseline. |
| [provider/tushare_api_doc.md](provider/tushare_api_doc.md) | Tushare A-share/HK daily price interface and token rules. |
| [portfolio/trade_ledger_standard.md](portfolio/trade_ledger_standard.md) | Trade recording schema and weighted-average cost method. |
| [plans/2026-05-30_alpha_lite_data_rebalance_plan.md](plans/2026-05-30_alpha_lite_data_rebalance_plan.md) | Data-layer extraction, CSV vs SQLite assessment, and group rebalance history plan. |

## How To Use

- Start from the directory that matches the task area.
- Read the subdirectory's standard or API doc before editing related source code.
- If a directory does not exist yet, create it with a focused `index.md` or standard doc when the domain gains durable rules.
- Keep this top-level index short; add details to the matching subdirectory instead.

## Maintenance

- Update memory docs when a convention, API contract, workflow, or domain rule should survive across sessions.
- Do not copy secrets into memory files. Token locations may be documented; token values must not be documented.
- Runtime source files remain authoritative for implementation details; memory files document intended standards and durable decisions.
