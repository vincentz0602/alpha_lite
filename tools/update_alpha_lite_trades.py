from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from asset.config import ONEDRIVE_DIR
from storage.manager import StorageManager


BROKER_COSTS = {
    "PDD": 101.25,
    "BTG": 3.55,
}


def main() -> None:
    manager = StorageManager(Path(ONEDRIVE_DIR))
    valuations = manager._read_csv_safe(manager.valuations_path, [])
    if valuations.empty:
        raise RuntimeError("valuations.csv is empty")

    latest = (
        valuations.sort_values("date", kind="mergesort")
        .drop_duplicates(subset=["asset_code"], keep="last")
        .fillna("")
    )
    latest["asset_code"] = latest["asset_code"].astype(str).str.upper()
    latest_map = {row["asset_code"]: row for _, row in latest.iterrows()}
    as_of = date.today().isoformat()
    rows = []

    for code, avg_cost in BROKER_COSTS.items():
        if code not in latest_map:
            raise RuntimeError(f"formal holding not found: {code}")
        asset = latest_map[code]
        quantity = float(asset.get("quantity") or 0)
        if quantity <= 0:
            raise RuntimeError(f"formal holding is not open: {code}")
        gross_local = round(quantity * avg_cost, 6)
        fx_rate = float(asset.get("fx_rate") or 1)
        rows.append({
            "uid": f"broker-cost-reset-{as_of}-{code}",
            "date": as_of,
            "asset_code": code,
            "asset_name": str(asset.get("asset_name") or code),
            "market": str(asset.get("market") or ""),
            "currency": str(asset.get("currency") or "CNY").upper(),
            "side": "RESET",
            "quantity": quantity,
            "price": avg_cost,
            "fee": 0.0,
            "tax": 0.0,
            "fee_source": "none",
            "fx_rate": fx_rate,
            "gross_local": gross_local,
            "net_local": gross_local,
            "gross_cny": round(gross_local * fx_rate, 2),
            "net_cny": round(gross_local * fx_rate, 2),
            "source_type": "broker_cost_reconciliation",
            "source_id": "BOCI_REPORTED_AVG_COST",
            "notes": "Broker-reported remaining average cost; formal holding quantity is authoritative",
        })

    manager._append_csv_safe(manager.trades_path, pd.DataFrame(rows), unique_cols=["uid"])
    for row in rows:
        print(
            f"{row['asset_code']}: quantity={row['quantity']:g}, "
            f"avg_cost={row['price']:g} {row['currency']}"
        )


if __name__ == "__main__":
    main()
