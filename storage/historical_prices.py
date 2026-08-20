import csv
import json
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from providers.contracts import Market, ProviderResult
from storage.atomic_io import replace_with_retry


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
    last_error: str = ""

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
            "last_error": self.last_error,
            "percent": self.percent,
        }


class HistoricalPriceStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.progress = HistoricalPriceProgress()
        self._lock = threading.RLock()
        self._loaded = False
        self._file_signature: Optional[Tuple[int, int]] = None
        self._rows: List[Dict[str, str]] = []
        self._close_index: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        self._live_index: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}

    def latest_close(self, symbol: str, market: Market, as_of: date, allow_stale_days: int = 7) -> Optional[ProviderResult]:
        key = (self._normalize_symbol(symbol), self._market_value(market))
        with self._lock:
            self._ensure_loaded_locked()
            min_date = as_of - timedelta(days=allow_stale_days) if allow_stale_days >= 0 else date.min
            for row in reversed(self._close_index.get(key, [])):
                row_date = self._row_date(row)
                if row_date is None or row_date > as_of:
                    continue
                if row_date < min_date:
                    break
                return self._result_from_row(row, as_of, from_historical=True)
        return None

    def live_sample(self, symbol: str, market: Market, trade_date: date, sample_bucket: str) -> Optional[ProviderResult]:
        key = (
            self._normalize_symbol(symbol),
            self._market_value(market),
            trade_date.isoformat(),
            str(sample_bucket or ""),
        )
        with self._lock:
            self._ensure_loaded_locked()
            row = self._live_index.get(key)
            return self._result_from_row(row, trade_date, from_historical=True) if row else None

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
        self.upsert_results([{
            "symbol": symbol,
            "market": market,
            "trade_date": trade_date,
            "price_kind": price_kind,
            "result": result,
            "sample_bucket": sample_bucket,
            "sampled_at": sampled_at,
        }])

    def upsert_results(self, entries: List[Dict[str, object]]) -> int:
        """Atomically upsert a batch and rebuild the in-memory index once."""
        normalized_entries = [self._normalize_entry(entry) for entry in entries]
        normalized_entries = [entry for entry in normalized_entries if entry is not None]
        if not normalized_entries:
            return 0

        with self._lock:
            self._ensure_loaded_locked()
            rows_by_key = {self._row_key(row): row for row in self._rows}
            for row in normalized_entries:
                rows_by_key[self._row_key(row)] = row
            rows = sorted(
                rows_by_key.values(),
                key=lambda row: (
                    str(row.get("market") or ""),
                    str(row.get("symbol") or ""),
                    str(row.get("trade_date") or ""),
                    str(row.get("price_kind") or ""),
                    str(row.get("sample_bucket") or ""),
                ),
            )
            self._write_rows_locked(rows)
            self._rows = rows
            self._rebuild_indexes_locked()
        return len(normalized_entries)

    def refresh(self) -> None:
        with self._lock:
            self._ensure_loaded_locked(force=True)

    def row_count(self) -> int:
        with self._lock:
            self._ensure_loaded_locked()
            return len(self._rows)

    def start_progress(self, total_items: int) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        self.progress = HistoricalPriceProgress(total_items=max(int(total_items), 0), started_at=now, updated_at=now)

    def advance_progress(self, *, symbol: str = "", market: str = "", failed: bool = False, error: str = "") -> None:
        self.progress.completed_items += 1
        if failed:
            self.progress.failed_items += 1
        self.progress.current_symbol = symbol
        self.progress.current_market = market
        self.progress.updated_at = datetime.now().isoformat(timespec="seconds")
        self.progress.last_error = str(error or "")

    def _read_rows(self) -> List[Dict[str, str]]:
        with self._lock:
            self._ensure_loaded_locked()
            return [dict(row) for row in self._rows]

    def _write_rows(self, rows: List[Dict[str, str]]) -> None:
        with self._lock:
            self._write_rows_locked(rows)
            self._rows = [dict(row) for row in rows]
            self._rebuild_indexes_locked()

    def _write_rows_locked(self, rows: List[Dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temp_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=HISTORICAL_PRICE_COLUMNS)
                writer.writeheader()
                for row in rows:
                    writer.writerow({column: row.get(column, "") for column in HISTORICAL_PRICE_COLUMNS})
            replace_with_retry(temp_path, self.path)
            self._file_signature = self._current_signature()
            self._loaded = True
        finally:
            temp_path.unlink(missing_ok=True)

    def _normalize_entry(self, entry: Dict[str, object]) -> Optional[Dict[str, str]]:
        result = entry.get("result")
        if not isinstance(result, ProviderResult) or not result.ok:
            return None
        price = self._extract_price(result.data)
        if price <= 0:
            return None
        fallback_date = entry.get("trade_date")
        if not isinstance(fallback_date, date):
            return None
        trade_date = self._result_trade_date(result, fallback_date)
        market = entry.get("market")
        market_value = self._market_value(market)
        normalized_kind = str(entry.get("price_kind") or "close").strip().lower()
        sample_bucket = str(entry.get("sample_bucket") or "")
        sampled_at = str(entry.get("sampled_at") or "")
        raw = dict(result.raw) if isinstance(result.raw, dict) else {}
        raw.update({
            "provider_id": result.source,
            "price_kind": normalized_kind,
            "from_historical": False,
            "sample_bucket": sample_bucket,
            "sampled_at": sampled_at,
        })
        return {
            "symbol": self._normalize_symbol(entry.get("symbol")),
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
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }

    def _ensure_loaded_locked(self, force: bool = False) -> None:
        signature = self._current_signature()
        if self._loaded and not force and signature == self._file_signature:
            return
        rows: List[Dict[str, str]] = []
        if self.path.exists():
            with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    rows.append({column: str(row.get(column) or "") for column in HISTORICAL_PRICE_COLUMNS})
        self._rows = rows
        self._file_signature = signature
        self._loaded = True
        self._rebuild_indexes_locked()

    def _rebuild_indexes_locked(self) -> None:
        close_index: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        live_index: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}
        for row in self._rows:
            symbol = self._normalize_symbol(row.get("symbol"))
            market = str(row.get("market") or "")
            if row.get("price_kind") == "close":
                close_index.setdefault((symbol, market), []).append(row)
            elif row.get("price_kind") == "live":
                live_index[(symbol, market, str(row.get("trade_date") or ""), str(row.get("sample_bucket") or ""))] = row
        for rows in close_index.values():
            rows.sort(key=lambda row: str(row.get("trade_date") or ""))
        self._close_index = close_index
        self._live_index = live_index

    def _current_signature(self) -> Optional[Tuple[int, int]]:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    @classmethod
    def _row_key(cls, row: Dict[str, str]) -> Tuple[str, str, str, str, str]:
        return (
            cls._normalize_symbol(row.get("symbol")),
            str(row.get("market") or ""),
            str(row.get("trade_date") or ""),
            str(row.get("price_kind") or ""),
            str(row.get("sample_bucket") or ""),
        )

    @staticmethod
    def _result_trade_date(result: ProviderResult, fallback: date) -> date:
        raw = result.raw if isinstance(result.raw, dict) else {}
        for candidate in [raw.get("trade_date"), raw.get("date"), result.as_of]:
            if isinstance(candidate, datetime):
                return candidate.date()
            if isinstance(candidate, date):
                return candidate
            value = str(candidate or "").strip()
            if not value:
                continue
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                continue
        return fallback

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
