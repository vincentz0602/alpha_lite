from datetime import date, timedelta
from typing import Optional


class AkShareProvider:
    def __init__(self):
        self.last_error = ""
        try:
            import akshare as ak

            self.ak = ak
        except Exception as error:
            self.ak = None
            self.last_error = str(error)

    def get_hk_daily_close(self, symbol: str, as_of: Optional[date] = None):
        self.last_error = ""
        if self.ak is None:
            self.last_error = self.last_error or "akshare is not installed"
            return None

        normalized = self._normalize_hk_symbol(symbol)
        target_date = as_of or date.today()
        try:
            df = self.ak.stock_hk_daily(symbol=normalized, adjust="")
            if df is None or df.empty:
                self.last_error = f"No AkShare HK daily price returned for {symbol}"
                return None
            work = df.copy()
            if "date" not in work.columns or "close" not in work.columns:
                self.last_error = f"AkShare HK daily columns missing for {symbol}"
                return None
            work["date"] = self._to_date_series(work["date"])
            work = work.dropna(subset=["date"])
            work = work[work["date"] <= target_date].sort_values("date")
            if work.empty:
                self.last_error = f"No AkShare HK daily close before {target_date.isoformat()} for {symbol}"
                return None
            row = work.iloc[-1]
            price = float(row["close"])
            price_date = row["date"]
            return {
                "price": price,
                "date": price_date.isoformat(),
                "symbol": normalized,
                "endpoint": "stock_hk_daily",
            }
        except Exception as error:
            self.last_error = str(error)
            return None

    @staticmethod
    def _normalize_hk_symbol(symbol: str) -> str:
        value = str(symbol or "").strip().upper()
        value = value.replace(".HK", "").replace("HK", "")
        value = "".join(ch for ch in value if ch.isdigit())
        return value.zfill(5) if value else value

    @staticmethod
    def _to_date_series(series):
        import pandas as pd

        converted = pd.to_datetime(series, errors="coerce")
        return converted.dt.date