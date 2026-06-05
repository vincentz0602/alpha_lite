import json
import os
import socket
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOKEN_DIR = PROJECT_ROOT / "token"


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip().lstrip("\ufeff"), value.strip().strip('"').strip("'"))


@dataclass
class FMPDataProbe:
    name: str
    path: str
    params: Dict[str, Any]
    ok: bool
    status: Optional[int]
    records: int
    fields: List[str]
    error: Optional[str] = None


class FMPClient:
    """Client for Financial Modeling Prep's stable API."""

    base_url = "https://financialmodelingprep.com/stable"

    supported_data = {
        "quote": "实时/最新行情、价格、市值、成交量、EPS、PE、交易所等",
        "historical_price_eod": "历史日线 EOD 行情，用于获取最近前一交易日收盘价",
        "historical_price_bars": "历史日线 OHLCV 区间行情，用于 agent price bars 与回溯分析",
        "fx_previous_close": "外汇历史 EOD 收盘价，用于 USD/CNY、HKD/CNY 及反向换算",
        "profile": "公司资料、行业、板块、官网、Beta、CEO、员工数、IPO 日期等",
        "income_statement": "利润表：收入、毛利、营业利润、净利润、EPS、税费等",
        "balance_sheet": "资产负债表：现金、资产、负债、权益、债务、流动资产/负债等",
        "cash_flow_statement": "现金流量表：经营现金流、资本开支、自由现金流、回购、股息等",
        "key_metrics": "关键指标：ROIC、ROE、每股收入、每股现金流、估值倍数等",
        "ratios": "财务比率：估值、利润率、周转率、流动性、杠杆和 per-share 指标等",
        "ratios_ttm": "TTM 财务比率：适合 ai-hedge-fund financial metrics 的 ttm 模式",
        "financial_growth": "财务增长：收入、净利、EPS、现金流、股息等增长率",
        "analyst_estimates": "分析师预测：未来收入、EBITDA、EBIT、净利、EPS 等估计",
        "discounted_cash_flow": "FMP 官方 DCF 估值结果，如 DCF 价值、股价等",
    }

    endpoint_specs = {
        "quote": ("quote", {"symbol": "{symbol}"}),
        "profile": ("profile", {"symbol": "{symbol}"}),
        "income_statement": ("income-statement", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "balance_sheet": ("balance-sheet-statement", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "cash_flow_statement": ("cash-flow-statement", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "key_metrics": ("key-metrics", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "ratios": ("ratios", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "ratios_ttm": ("ratios-ttm", {"symbol": "{symbol}", "limit": 5}),
        "financial_growth": ("financial-growth", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "analyst_estimates": ("analyst-estimates", {"symbol": "{symbol}", "period": "annual", "limit": 5}),
        "discounted_cash_flow": ("discounted-cash-flow", {"symbol": "{symbol}"}),
    }

    def __init__(self, api_key: Optional[str] = None, timeout: int = 20):
        _load_env_file(TOKEN_DIR / "fmp.env")
        _load_env_file(TOKEN_DIR / ".env")
        self.api_key = api_key or os.getenv("FMP_API_KEY")
        if not self.api_key:
            raise ValueError("FMP_API_KEY is required. Set it in token/fmp.env, token/.env, or pass api_key explicitly.")
        self.timeout = timeout

    def get(self, path: str, **params: Any) -> Any:
        query = {key: value for key, value in params.items() if value is not None}
        query["apikey"] = self.api_key
        url = f"{self.base_url}/{path}?{urlencode(query)}"
        request = Request(url, headers={"User-Agent": "alpha_lite-fmp/1.0"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = response.read().decode("utf-8")
        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"FMP request failed: {path} HTTP {error.code}: {body}") from error
        return json.loads(payload)

    def fetch_supported_data(self, symbol: str, limit: int = 5) -> Dict[str, Any]:
        results: Dict[str, Any] = {}
        for name, (path, params) in self.endpoint_specs.items():
            formatted = self._format_params(params, symbol, limit)
            results[name] = self.get(path, **formatted)
        return results

    def probe_supported_data(self, symbol: str, limit: int = 5) -> List[FMPDataProbe]:
        probes: List[FMPDataProbe] = []
        for name, (path, params) in self.endpoint_specs.items():
            formatted = self._format_params(params, symbol, limit)
            try:
                data = self.get(path, **formatted)
                rows = data if isinstance(data, list) else [data]
                first_row = next((row for row in rows if isinstance(row, dict)), {})
                probes.append(
                    FMPDataProbe(
                        name=name,
                        path=path,
                        params={key: value for key, value in formatted.items() if key != "apikey"},
                        ok=True,
                        status=200,
                        records=len(rows),
                        fields=list(first_row.keys()),
                    )
                )
            except HTTPError as error:
                probes.append(FMPDataProbe(name, path, formatted, False, error.code, 0, [], str(error)))
            except (URLError, TimeoutError, socket.timeout, OSError, RuntimeError, json.JSONDecodeError, ValueError) as error:
                probes.append(FMPDataProbe(name, path, formatted, False, None, 0, [], str(error)))
        return probes

    def quote(self, symbol: str) -> Dict[str, Any]:
        return self._first_dict(self.get("quote", symbol=symbol))

    def historical_price_bars(self, symbol: str, start_date: date | str, end_date: date | str) -> List[Dict[str, Any]]:
        start = self._normalize_date_value(start_date)
        end = self._normalize_date_value(end_date)
        rows = self._list_of_dicts(self.get("historical-price-eod/full", symbol=symbol, **{"from": start, "to": end}))
        rows = [
            row
            for row in rows
            if row.get("date") and row.get("open") is not None and row.get("high") is not None and row.get("low") is not None and row.get("close") is not None
        ]
        rows.sort(key=lambda row: row["date"])
        return rows

    def previous_close(self, symbol: str, as_of: Optional[date] = None, lookback_days: int = 10) -> Dict[str, Any]:
        end = (as_of or date.today()) - timedelta(days=1)
        start = end - timedelta(days=lookback_days)
        rows = self._list_of_dicts(self.get("historical-price-eod/full", symbol=symbol, **{"from": start.isoformat(), "to": end.isoformat()}))
        rows = [row for row in rows if row.get("close") is not None and row.get("date")]
        rows.sort(key=lambda row: row["date"], reverse=True)
        return rows[0] if rows else {}

    def previous_fx_close(self, from_currency: str, to_currency: str, as_of: Optional[date] = None, lookback_days: int = 10) -> Dict[str, Any]:
        source_currency = from_currency.strip().upper()
        target_currency = to_currency.strip().upper()
        if source_currency == target_currency:
            return {"symbol": f"{source_currency}{target_currency}", "date": (as_of or date.today()).isoformat(), "close": 1.0}

        direct_symbol = f"{source_currency}{target_currency}"
        direct = self.previous_close(direct_symbol, as_of, lookback_days)
        if direct:
            return direct

        inverse_symbol = f"{target_currency}{source_currency}"
        inverse = self.previous_close(inverse_symbol, as_of, lookback_days)
        if inverse and inverse.get("close"):
            inverse_close = float(inverse["close"])
            return {**inverse, "symbol": direct_symbol, "close": 1 / inverse_close, "derived_from": inverse_symbol}
        return {}

    def cash_flow_statement(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("cash-flow-statement", symbol=symbol, period=period, limit=limit))

    def income_statement(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("income-statement", symbol=symbol, period=period, limit=limit))

    def key_metrics(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("key-metrics", symbol=symbol, period=period, limit=limit))

    def ratios(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("ratios", symbol=symbol, period=period, limit=limit))

    def ratios_ttm(self, symbol: str, limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("ratios-ttm", symbol=symbol, limit=limit))

    def financial_growth(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("financial-growth", symbol=symbol, period=period, limit=limit))

    def analyst_estimates(self, symbol: str, period: str = "annual", limit: int = 5) -> List[Dict[str, Any]]:
        return self._list_of_dicts(self.get("analyst-estimates", symbol=symbol, period=period, limit=limit))

    def fmp_discounted_cash_flow(self, symbol: str) -> Dict[str, Any]:
        return self._first_dict(self.get("discounted-cash-flow", symbol=symbol))

    def _format_params(self, params: Dict[str, Any], symbol: str, limit: int) -> Dict[str, Any]:
        formatted = {}
        for key, value in params.items():
            if value == "{symbol}":
                formatted[key] = symbol
            elif key == "limit":
                formatted[key] = min(int(value), limit)
            else:
                formatted[key] = value
        return formatted

    @staticmethod
    def _normalize_date_value(value: date | str) -> str:
        if isinstance(value, date):
            return value.isoformat()
        return str(value)

    @staticmethod
    def _first_dict(data: Any) -> Dict[str, Any]:
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        if isinstance(data, dict):
            return data
        return {}

    @staticmethod
    def _list_of_dicts(data: Any) -> List[Dict[str, Any]]:
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            return [data]
        return []