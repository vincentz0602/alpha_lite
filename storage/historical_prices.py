import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from providers.contracts import Market, ProviderResult


HISTORICAL_PRICE_COLUMNS = [
    "symbol",
    "market",
    "trade_date",
    "price_kind",
    "price",
    "source",
    "provider_id",
    "sample_bucket",
    "sampled_at",
    "raw_json",
    "warnings_json",
    "updated_at",
]


@dataclass
class HistoricalPriceProgress:
    total_items: int = 0
    completed_items: int = 0
    failed_items: int = 0
    current_symbol: str = ""
    current_market: str = ""
    started_at: str = ""
    updated_at: str = ""

    @property
    def percent(self) -> float:
        if self.total_items <= 0:
            return 100.0
        return round((self.completed_items / self.total_items) * 100, 2)

    def to_dict(self) -> Dict[str, object]:
        return {
            "total_items": self.total_items,
            "completed_items": self.completed_items,
            "failed_items": self.failed_items,
            "current_symbol": self.current_symbol,
            "current_market": self.current_market,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "percent": self.percent,
        }


class HistoricalPriceStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.progress = HistoricalPriceProgress()

    def latest_close(self, symbol: str, market: Market, as_of: date, allow_stale_days: int = 7) -> Optional[ProviderResult]:
        rows = [
            row for row in self._read_rows()
            if self._same_asset(row, symbol, market)
            and row.get("price_kind") == "close"
            and self._row_date(row) is not None
            and self._row_date(row) <= as_of
        ]
        if allow_stale_days >= 0:
            min_date = as_of - timedelta(days=allow_stale_days)
            rows = [row for row in rows if self._row_date(row) >= min_date]
        if not rows:
            return None
        row = max(rows, key=lambda item: self._row_date(item) or date.min)
        return self._result_from_row(row, as_of, from_historical=True)

    def live_sample(self, symbol: str, market: Market, trade_date: date, sample_bucket: str) -> Optional[ProviderResult]:
        rows = [
            row for row in self._read_rows()
            if self._same_asset(row, symbol, market)
            and row.get("price_kind") == "live"
            and row.get("trade_date") == trade_date.isoformat()
            and row.get("sample_bucket") == sample_bucket
        ]
        if not rows:
            return None
        row = max(rows, key=lambda item: item.get("updated_at") or "")
        return self._result_from_row(row, trade_date, from_historical=True)

    def upsert_result(
        self,
        symbol: str,
        market: Market,
        trade_date: date,
        price_kind: str,
        result: ProviderResult,
        *,
        sample_bucket: str = "",
        sampled_at: str = "",
    ) -> None:
        if not result.ok:
            return
        price = self._extract_price(result.data)
        if price <= 0:
            return
        normalized_symbol = self._normalize_symbol(symbol)
        market_value = self._market_value(market)
        normalized_kind = str(price_kind or "close").strip().lower()
        now = datetime.now().isoformat(timespec="seconds")
        raw = dict(result.raw) if isinstance(result.raw, dict) else {}
        raw.update({
            "provider_id": result.source,
            "price_kind": normalized_kind,
            "from_historical": False,
            "sample_bucket": sample_bucket,
            "sampled_at": sampled_at,
        })
        new_row = {
            "symbol": normalized_symbol,
            "market": market_value,
            "trade_date": trade_date.isoformat(),
            "price_kind": normalized_kind,
            "price": str(price),
            "source": result.source,
            "provider_id": result.source,
            "sample_bucket": sample_bucket,
            "sampled_at": sampled_at,
            "raw_json": json.dumps(raw, ensure_ascii=False, default=str),
            "warnings_json": json.dumps(result.warnings, ensure_ascii=False, default=str),
            "updated_at": now,
        }

        rows = self._read_rows()
        key = (normalized_symbol, market_value, trade_date.isoformat(), normalized_kind, sample_bucket)
        replaced = False
        for index, row in enumerate(rows):
            row_key = (
                self._normalize_symbol(row.get("symbol")),
                str(row.get("market") or ""),
                str(row.get("trade_date") or ""),
                str(row.get("price_kind") or ""),
                str(row.get("sample_bucket") or ""),
            )
            if row_key == key:
                rows[index] = new_row
                replaced = True
                break
        if not replaced:
            rows.append(new_row)
        self._write_rows(rows)

    def start_progress(self, total_items: int) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        self.progress = HistoricalPriceProgress(total_items=max(int(total_items), 0), started_at=now, updated_at=now)

    def advance_progress(self, *, symbol: str = "", market: str = "", failed: bool = False) -> None:
        self.progress.completed_items += 1
        if failed:
            self.progress.failed_items += 1
        self.progress.current_symbol = symbol
        self.progress.current_market = market
        self.progress.updated_at = datetime.now().isoformat(timespec="seconds")

    def _read_rows(self) -> List[Dict[str, str]]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            rows = []
            for row in reader:
                normalized = {column: str(row.get(column) or "") for column in HISTORICAL_PRICE_COLUMNS}
                rows.append(normalized)
            return rows

    def _write_rows(self, rows: List[Dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=HISTORICAL_PRICE_COLUMNS)
            writer.writeheader()
            for row in rows:
                writer.writerow({column: row.get(column, "") for column in HISTORICAL_PRICE_COLUMNS})

    def _result_from_row(self, row: Dict[str, str], requested_as_of: date, *, from_historical: bool) -> ProviderResult:
        row_date = self._row_date(row)
        raw = self._json_loads(row.get("raw_json"), {})
        raw.update({
            "provider_id": row.get("provider_id") or row.get("source") or "historical_prices",
            "price_kind": row.get("price_kind") or "close",
            "as_of": requested_as_of.isoformat(),
            "date": row.get("trade_date") or "",
            "from_historical": from_historical,
            "sample_bucket": row.get("sample_bucket") or "",
            "sampled_at": row.get("sampled_at") or "",
            "stale": bool(row_date and row_date != requested_as_of and row.get("price_kind") == "close"),
        })
        warnings = self._json_loads(row.get("warnings_json"), [])
        if raw.get("stale") and "stale" not in warnings:
            warnings.append("stale")
        return ProviderResult.success(
            row.get("source") or row.get("provider_id") or "historical_prices",
            self._extract_price(row.get("price")),
            as_of=row_date or requested_as_of,
            raw=raw,
            warnings=warnings,
        )

    @classmethod
    def _same_asset(cls, row: Dict[str, str], symbol: str, market: Market) -> bool:
        return cls._normalize_symbol(row.get("symbol")) == cls._normalize_symbol(symbol) and str(row.get("market") or "") == cls._market_value(market)

    @staticmethod
    def _row_date(row: Dict[str, str]) -> Optional[date]:
        try:
            return date.fromisoformat(str(row.get("trade_date") or ""))
        except ValueError:
            return None

    @staticmethod
    def _json_loads(value: object, default: object):
        if value is None or value == "":
            return default
        try:
            return json.loads(str(value))
        except (TypeError, json.JSONDecodeError):
            return default

    @staticmethod
    def _extract_price(value: object) -> float:
        if isinstance(value, dict):
            value = value.get("price")
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _normalize_symbol(symbol: object) -> str:
        return str(symbol or "").strip().upper()

    @staticmethod
    def _market_value(market: Market) -> str:
        return market.value if isinstance(market, Market) else str(market or "")