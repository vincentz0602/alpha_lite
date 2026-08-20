from __future__ import annotations

import argparse
import csv
import shutil
from datetime import datetime
from pathlib import Path


SNAPSHOTS = {
    "2026-05-17": ("valuations.csv.20260527_005137.bak", 10197626.82),
    "2026-05-28": ("valuations.csv.20260531_195340.bak", 9816613.96),
    "2026-05-29": ("valuations.csv.20260531_195340.bak", 9795350.29),
    "2026-05-30": ("valuations.csv.20260531_195340.bak", 9897295.67),
    "2026-06-30": ("valuations.csv.20260704_131755.bak", 9465575.14),
    "2026-07-04": ("valuations.csv.20260813_003454.bak", 10222126.97),
    "2026-07-08": ("valuations.csv.20260813_003454.bak", 10253909.46),
    "2026-07-09": ("valuations.csv.20260813_003454.bak", 10265732.53),
    "2026-07-11": ("valuations.csv.20260813_003454.bak", 10238617.61),
    "2026-07-13": ("valuations.csv.20260813_003454.bak", 10217075.16),
    "2026-07-15": ("valuations.csv.20260813_003454.bak", 10286371.42),
    "2026-07-31": ("valuations.csv.20260813_003454.bak", 9715327.05),
    "2026-08-01": ("valuations.csv.20260813_003454.bak", 9802350.42),
    "2026-08-07": ("valuations.csv.20260813_003454.bak", 9953495.01),
    "2026-08-10": ("valuations.csv.20260813_003454.bak", 11051785.15),
    "2026-08-11": ("valuations.csv.20260813_003454.bak", 11024673.15),
}


def restore(data_dir: Path) -> Path:
    backup_dir = data_dir / "backup"
    output = data_dir / "portfolio_history.csv"
    restored = []
    for snapshot_date, (filename, expected_total) in SNAPSHOTS.items():
        source = backup_dir / filename
        if not source.exists():
            raise FileNotFoundError(source)
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            matching = [row for row in csv.DictReader(handle) if row.get("date") == snapshot_date]
        by_code = {str(row.get("asset_code") or "").strip().upper(): row for row in matching}
        total = round(sum(float(row.get("value_cny") or 0) for row in by_code.values()), 2)
        if abs(total - expected_total) > 0.02:
            raise ValueError(f"{snapshot_date} total mismatch: expected {expected_total}, got {total}")
        restored.append({
            "date": snapshot_date,
            "total_value_cny": f"{total:.2f}",
            "asset_count": len(by_code),
            "coverage_pct": "100.00",
            "source": "restored_valuation_backup",
            "notes": f"restored from {filename}",
        })

    if output.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(output, backup_dir / f"portfolio_history.csv.{stamp}.bak")
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(restored[0]))
        writer.writeheader()
        writer.writerows(restored)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore validated total-asset history from valuation backups.")
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    print(restore(args.data_dir.resolve()))


if __name__ == "__main__":
    main()
