import csv
import json
import threading
import uuid
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from storage.historical_prices import HistoricalPriceStore
from storage.atomic_io import replace_with_retry
from providers.contracts import Market, ProviderResult


HISTORICAL_FX_COLUMNS = ["date", "currency", "target_currency", "close", "source", "error"]


class HistoricalFxStore:
    """Indexed, atomic CSV store for canonical daily FX closes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._loaded = False
        self._file_signature: Optional[Tuple[int, int]] = None
        self._rows: List[Dict[str, str]] = []
        self._index: Dict[Tuple[str, str], List[Dict[str, str]]] = {}

    def latest(self, currency: str, target_currency: str, as_of: date) -> Optional[Dict[str, object]]:
        source = self._normalize_currency(currency)
        target = self._normalize_currency(target_currency)
        if not source or not target:
            return None
        if source == target:
            return {
                "date": as_of.isoformat(),
                "currency": source,
                "target_currency": target,
                "close": 1.0,
                "source": "identity",
                "error": "",
                "derived": False,
            }
        with self._lock:
            self._ensure_loaded_locked()
            direct = self._latest_row_locked(source, target, as_of)
            if direct is not None:
                return self._public_row(direct, derived=False)
            inverse = self._latest_row_locked(target, source, as_of)
            if inverse is None:
                return None
            inverse_rate = self._to_float(inverse.get("close"))
            if inverse_rate <= 0:
                return None
            row = self._public_row(inverse, derived=True)
            row.update({
                "currency": source,
                "target_currency": target,
                "close": 1.0 / inverse_rate,
                "source": f"inverse:{inverse.get('source') or 'historical_fx'}",
            })
            return row

    def upsert(self, currency: str, target_currency: str, as_of: date, rate: float, source: str, error: str = "") -> bool:
        normalized_rate = self._to_float(rate)
        source_currency = self._normalize_currency(currency)
        target = self._normalize_currency(target_currency)
        if not source_currency or not target or normalized_rate <= 0:
            return False
        new_row = {
            "date": as_of.isoformat(),
            "currency": source_currency,
            "target_currency": target,
            "close": str(round(normalized_rate, 8)),
            "source": str(source or "historical_fx"),
            "error": str(error or ""),
        }
        with self._lock:
            self._ensure_loaded_locked()
            rows_by_key = {self._row_key(row): row for row in self._rows}
            rows_by_key[self._row_key(new_row)] = new_row
            rows = sorted(
                rows_by_key.values(),
                key=lambda row: (
                    str(row.get("currency") or ""),
                    str(row.get("target_currency") or ""),
                    str(row.get("date") or ""),
                ),
            )
            self._write_rows_locked(rows)
            self._rows = rows
            self._rebuild_index_locked()
        return True

    def rows(self) -> List[Dict[str, str]]:
        with self._lock:
            self._ensure_loaded_locked()
            return [dict(row) for row in self._rows]

    def row_count(self) -> int:
        with self._lock:
            self._ensure_loaded_locked()
            return len(self._rows)

    def refresh(self) -> None:
        with self._lock:
            self._ensure_loaded_locked(force=True)

    def _latest_row_locked(self, currency: str, target_currency: str, as_of: date) -> Optional[Dict[str, str]]:
        for row in reversed(self._index.get((currency, target_currency), [])):
            row_date = str(row.get("date") or "")
            if row_date and row_date <= as_of.isoformat():
                return row
        return None

    def _ensure_loaded_locked(self, force: bool = False) -> None:
        signature = self._current_signature()
        if self._loaded and not force and signature == self._file_signature:
            return
        rows: List[Dict[str, str]] = []
        if self.path.exists():
            with self.path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    rows.append({column: str(row.get(column) or "") for column in HISTORICAL_FX_COLUMNS})
        self._rows = rows
        self._loaded = True
        self._file_signature = signature
        self._rebuild_index_locked()

    def _rebuild_index_locked(self) -> None:
        index: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
        for row in self._rows:
            key = (
                self._normalize_currency(row.get("currency")),
                self._normalize_currency(row.get("target_currency")),
            )
            index.setdefault(key, []).append(row)
        for rows in index.values():
            rows.sort(key=lambda row: str(row.get("date") or ""))
        self._index = index

    def _write_rows_locked(self, rows: List[Dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temp_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=HISTORICAL_FX_COLUMNS)
                writer.writeheader()
                for row in rows:
                    writer.writerow({column: row.get(column, "") for column in HISTORICAL_FX_COLUMNS})
            replace_with_retry(temp_path, self.path)
            self._file_signature = self._current_signature()
            self._loaded = True
        finally:
            temp_path.unlink(missing_ok=True)

    def _current_signature(self) -> Optional[Tuple[int, int]]:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    @classmethod
    def _row_key(cls, row: Dict[str, str]) -> Tuple[str, str, str]:
        return (
            str(row.get("date") or ""),
            cls._normalize_currency(row.get("currency")),
            cls._normalize_currency(row.get("target_currency")),
        )

    @staticmethod
    def _normalize_currency(value: object) -> str:
        return str(value or "").strip().upper()

    @staticmethod
    def _to_float(value: object) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _public_row(cls, row: Dict[str, str], *, derived: bool) -> Dict[str, object]:
        return {
            "date": str(row.get("date") or ""),
            "currency": cls._normalize_currency(row.get("currency")),
            "target_currency": cls._normalize_currency(row.get("target_currency")),
            "close": cls._to_float(row.get("close")),
            "source": str(row.get("source") or "historical_fx"),
            "error": str(row.get("error") or ""),
            "derived": derived,
        }


class MarketDataRepository:
    def __init__(self, historical_prices_path: str | Path, historical_fx_path: str | Path):
        self.prices = HistoricalPriceStore(historical_prices_path)
        self.fx = HistoricalFxStore(historical_fx_path)

    def status(self) -> Dict[str, object]:
        return {
            "historical_price_rows": self.prices.row_count(),
            "historical_fx_rows": self.fx.row_count(),
            "historical_prices_path": str(self.prices.path),
            "historical_fx_path": str(self.fx.path),
        }

    def migrate_provider_price_cache(self, provider_cache_path: str | Path) -> Dict[str, int]:
        """Import successful legacy EOD price responses into the canonical price store."""
        path = Path(provider_cache_path)
        stats = {"scanned": 0, "price_candidates": 0, "valid_entries": 0, "written_entries": 0}
        if not path.exists():
            return stats

        entries: List[Dict[str, object]] = []
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                stats["scanned"] += 1
                if str(row.get("ok") or "").strip().lower() not in {"1", "true", "yes"}:
                    continue
                request_key = self._json_loads(row.get("request_key"), [])
                if not isinstance(request_key, list) or len(request_key) < 9:
                    continue
                if str(request_key[0] or "").upper() != "PRICE":
                    continue
                params = dict(request_key[8]) if isinstance(request_key[8], list) else {}
                if str(params.get("price_kind") or "").lower() != "previous_close":
                    continue
                stats["price_candidates"] += 1
                symbol = str(row.get("symbol") or request_key[1] or "").strip().upper()
                try:
                    market = Market(str(row.get("market") or request_key[2] or ""))
                except ValueError:
                    continue
                response = self._json_loads(row.get("response_json"), None)
                raw = self._json_loads(row.get("raw_json"), {})
                warnings = self._json_loads(row.get("warnings_json"), [])
                fallback_date = self._parse_date((raw or {}).get("date") if isinstance(raw, dict) else None)
                if fallback_date is None:
                    fallback_date = self._parse_date(row.get("as_of"))
                if not symbol or fallback_date is None:
                    continue
                result = ProviderResult.success(
                    str(row.get("provider_id") or "provider_cache"),
                    response,
                    as_of=fallback_date,
                    raw=raw if isinstance(raw, dict) else {},
                    warnings=warnings if isinstance(warnings, list) else [],
                )
                entries.append({
                    "symbol": symbol,
                    "market": market,
                    "trade_date": fallback_date,
                    "price_kind": "close",
                    "result": result,
                })
                stats["valid_entries"] += 1
        stats["written_entries"] = self.prices.upsert_results(entries)
        return stats

    @staticmethod
    def _json_loads(value: object, default: object):
        if value is None or value == "":
            return default
        try:
            return json.loads(str(value))
        except (TypeError, json.JSONDecodeError):
            return default

    @staticmethod
    def _parse_date(value: object) -> Optional[date]:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
