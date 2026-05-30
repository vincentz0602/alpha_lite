import os
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Optional

import tushare as ts

from providers.base import PriceProvider
from providers.contracts import Market, normalize_market


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOKEN_DIR = PROJECT_ROOT / "token"


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            os.environ.setdefault("TUSHARE_TOKEN", line.strip().strip('"').strip("'"))
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip().lstrip("\ufeff"), value.strip().strip('"').strip("'"))


class TushareProvider(PriceProvider):
    """
    Tushare provider.
    负责通过 Tushare API 获取金融资产的每日收盘价。
    需要你在环境变量中配置 TUSHARE_TOKEN。
    """

    def __init__(self, token: Optional[str] = None):
        _load_env_file(TOKEN_DIR / "tushare.env")
        _load_env_file(TOKEN_DIR / ".env")
        self.token = token or os.getenv("TUSHARE_TOKEN")
        self.last_error = ""
        if self.token:
            ts.set_token(self.token)
            self.pro = ts.pro_api()
        else:
            self.pro = None
            print("Warning: TUSHARE_TOKEN 未配置，TushareProvider 实例化将无法成功请求接口。")

    def _format_ts_code(self, code: str, market: Market = Market.UNKNOWN) -> str:
        """
        转换系统内资产代码为 Tushare 要求的格式 (ts_code)
        例如：600519 -> 600519.SH, 0700.HK -> 00700.HK
        """
        normalized = str(code or "").strip().upper()
        market = normalize_market(market.value if isinstance(market, Market) else str(market))

        if normalized.endswith(".HK"):
            prefix = normalized[:-3]
            return f"{prefix.zfill(5)}.HK" if prefix.isdigit() else normalized

        if market == Market.HK and normalized.isdigit():
            return f"{normalized.zfill(5)}.HK"

        if len(normalized) == 6 and normalized.isdigit():
            if normalized.startswith("6"):
                return f"{normalized}.SH"
            if normalized.startswith("0") or normalized.startswith("3"):
                return f"{normalized}.SZ"

        return normalized

    def get_price(self, asset_code: str, dt: date) -> Optional[float]:
        data = self.get_daily_close(asset_code, dt)
        return float(data["close"]) if data else None

    def get_daily_close(self, asset_code: str, dt: date, market: Market = Market.UNKNOWN, lookback_days: int = 10) -> Optional[Dict[str, object]]:
        self.last_error = ""
        if not self.pro:
            self.last_error = "TUSHARE_TOKEN is not configured"
            return None

        market = normalize_market(market.value if isinstance(market, Market) else str(market))
        ts_code = self._format_ts_code(asset_code, market)
        end_date = dt.strftime("%Y%m%d")
        start_date = (dt - timedelta(days=lookback_days)).strftime("%Y%m%d")
        is_hk = market == Market.HK or ts_code.endswith(".HK")
        endpoint = "hk_daily" if is_hk else "daily"

        try:
            if is_hk:
                df = self.pro.hk_daily(ts_code=ts_code, start_date=start_date, end_date=end_date)
            else:
                df = self.pro.daily(ts_code=ts_code, start_date=start_date, end_date=end_date)
            if df is not None and not df.empty:
                df = df.sort_values("trade_date", ascending=False)
                row = df.iloc[0].to_dict()
                return {
                    "price": float(row["close"]),
                    "close": float(row["close"]),
                    "date": str(row.get("trade_date", "")),
                    "ts_code": ts_code,
                    "endpoint": endpoint,
                    "raw": row,
                }
            self.last_error = f"No rows returned from Tushare {endpoint} for {ts_code} between {start_date} and {end_date}"
            return None
        except Exception as error:
            self.last_error = f"Tushare {endpoint} failed for {ts_code} before {end_date}: {error}"
            print(self.last_error)
            return None