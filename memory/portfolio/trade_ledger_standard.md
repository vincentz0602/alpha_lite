# Trade Ledger Standard

This document defines how Alpha Lite records buy/sell operations and computes average cost.

## Objective

- Keep a durable transaction ledger as source of truth.
- Rebuild position quantity, average cost, and realized PnL from ledger rows.
- Support CNY valuation for multi-currency assets (USD/HKD/CNY).

## Storage Schema

File: `asset/storage/manager.py` -> `trades.csv`

Columns:

- `uid`: unique transaction id.
- `date`: trade date (`YYYY-MM-DD`).
- `asset_code`: normalized uppercase symbol.
- `asset_name`: optional name.
- `market`: market label (A股/美股/港股/etc).
- `currency`: trade currency.
- `side`: `BUY`, `SELL`, or internal `RESET`.
- `quantity`: shares/units.
- `price`: trade price in local currency.
- `fee`: commission and handling cost in local currency.
- `tax`: taxes in local currency.
- `fee_source`: `manual`, `estimated`, or `none`.
- `fx_rate`: trade-date conversion rate to CNY.
- `gross_local`: `quantity * price`.
- `net_local`: `BUY -> gross + fee + tax`, `SELL -> gross - fee - tax`.
- `gross_cny`: `gross_local * fx_rate`.
- `net_cny`: `net_local * fx_rate`.
- `notes`: optional free text.

## Cost Method

Alpha Lite uses weighted-average cost.

For each asset, sort by `date`, then `uid`:

1. `BUY`
- Increase position quantity.
- Increase position cost by `net_local` and `net_cny`.

2. `SELL`
- Average cost before sell:
  - `avg_local = cost_local / qty`
  - `avg_cny = cost_cny / qty`
- Realized PnL:
  - `realized_local += sell_net_local - avg_local * sell_qty`
  - `realized_cny += sell_net_cny - avg_cny * sell_qty`
- Reduce remaining position cost by sold portion.

3. If sell quantity exceeds current position, clip to current position and append a warning.

4. Internal `RESET`
- Created by the asset editor for stock snapshots.
- Sets current quantity and cost basis directly from the asset row.
- Used to make stock asset editing and trade-ledger calculations converge on the same current position model.

## API Conventions

- `GET /api/trades`: list raw trades; optional `asset_code` filter.
- `POST /api/trades`: append one trade row and auto-fill FX when not provided. Fees/taxes are manual-only; blank or zero means no fee is recorded.
- `POST /api/trades/bootstrap-from-assets`: import current stock assets from latest `valuations.csv` rows as initial `BUY` rows. Existing trade codes are skipped to avoid duplicates; cash/non-stock assets are skipped.
- `DELETE /api/trades/id/{uid}`: delete one trade row.
- `GET /api/trades/position-summary`: weighted-average position summary per asset.
- `GET /api/trades/history`: return undo/redo stack counts and latest action metadata.
- `POST /api/trades/undo`: restore the previous trade/asset snapshot from the file-backed undo stack.
- `POST /api/trades/redo`: reapply the latest undone trade/asset snapshot from the file-backed redo stack.
- `POST /api/cache/clear`: clear in-process provider cache and remove cache CSV files (`cached_prices.csv`, `historical_prices.csv`, `historical_fx.csv`) when present.
- `GET /api/fee-policy`: return current fee estimation policy.
- `POST /api/fee-policy`: replace fee estimation policy.
- `GET /api/portfolio/timeseries`: return daily or weekly trade-replayed portfolio snapshots. Query params: `start`, `end`, `freq=daily|weekly`.

## Fee Recording

File: `fee_policy.json`

Automatic fee estimation is disabled by default. Broker fees and taxes must be copied from the actual trade confirmation and entered manually.

Historical reference rules may exist in `fee_policy.json`, but they must not be applied during `POST /api/trades` unless the product explicitly re-enables estimation later:

- US/USD: `max(gross_local * 0.0003, 1.0)`.
- HK/HKD: `max(gross_local * 0.0003, 15.0)`.
- CN_A/CNY: `max(gross_local * 0.00025, 5.0)`.

Rules are keyed as `market|currency`. The app supports both UI labels (`美股`, `港股`, `A股`) and normalized market codes (`US`, `HK`, `CN_A`). If estimation is ever re-enabled, estimated rows must set `fee_source=estimated` so hidden costs remain auditable.

Initial holdings imported from current asset snapshots use `fee=0`, `tax=0`, and `fee_source=none`; they are bootstrap cost-basis rows, not real broker trades.

## Asset/Trade Synchronization

- Stock saves in the asset editor write an internal `RESET` row to `trades.csv`.
- BUY/SELL writes in the trade ledger recompute the matching stock row in `valuations.csv` from the weighted-average position summary.
- Synced stock asset rows use position quantity, average local cost, derived CNY FX, and remaining cost basis as `value_cny`.
- Non-stock assets are not mirrored into `trades.csv`.

## Undo/Redo History

Files:

- `trade_undo_stack.json`: latest-first undo source, capped at 50 snapshots.
- `trade_redo_stack.json`: redo source after undo.
- `trade_action_log.jsonl`: append-only action log for audit/backup review.

Undo/redo is a stack (last operation first), not FIFO. Each recorded entry stores before/after CSV text for `trades.csv` and `valuations.csv`, so rollbacks restore both the trade ledger and synchronized stock asset rows together.

## Performance Timeline

- Time-series snapshots are rebuilt from `trades.csv`; current holdings are not treated as source of truth.
- When `start` is after the first trade, all earlier trades are replayed first to initialize position state, then snapshots begin at `start`.
- BUY increases weighted-average cost by `net_local/net_cny`; SELL realizes PnL against pre-sale average cost and reduces remaining cost basis.
- Snapshot fields include total value, cost basis, unrealized PnL, realized PnL, net PnL, total fees, estimated fees, and per-holding valuation details.
- US stock valuation uses provider `PRICE` previous-close via FMP when available. Non-US or unavailable historical prices fall back to the latest trade price and mark source as `trade`/`manual`.
- Non-CNY holdings use provider `FX` previous-close by snapshot date when available; otherwise they fall back to the trade FX rate and carry the provider error in the snapshot.

## FX Rule

- For non-CNY trades, request FX via provider through `registry.fetch(DataRequest(...))`.
- Use previous-close FX for valuation consistency with the rest of Alpha Lite.
- If FX is unavailable and request does not provide `fx_rate`, reject write.

## Next-Step Extensions

- Add broker import parser (CSV/statement) into `trades.csv`.
- Add lot methods (FIFO/LIFO) as optional calculation profiles.
- Add persistent historical price/FX cache for long timeline ranges.

## Price Refresh Performance Note

The returns page can be slow if each stock price and FX rate is fetched serially from FMP. Use one-refresh-scope FX de-duplication, concurrent US price fetches, and a short in-process provider cache for repeated refreshes. Current app-side cache TTL: 300 seconds.
