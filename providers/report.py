import re
from datetime import date, datetime
from typing import Dict, Optional
from pathlib import Path
from providers.base import FXProvider, PriceProvider, PositionsProvider

class ReportProvider(FXProvider, PriceProvider, PositionsProvider):
    def __init__(self, report_path: str | Path):
        self.report_path = Path(report_path)
        self._cache_fx: Dict[str, float] = {}
        self._cache_prices: Dict[str, float] = {}
        self._cache_positions: Dict[str, float] = {}
        self._loaded = False
        
    def _load(self):
        if self._loaded:
            return
            
        with open(self.report_path, "r", encoding="utf-8") as f:
            content = f.read()
            
        # Parse FX: * USD/CNY = 6.81
        m_usd = re.search(r"USD/CNY = ([\d\.]+)", content)
        if m_usd:
            self._cache_fx["USD_CNY"] = float(m_usd.group(1))
            
        m_hkd = re.search(r"HKD/CNY = ([\d\.]+)", content)
        if m_hkd:
            self._cache_fx["HKD_CNY"] = float(m_hkd.group(1))
            
        # Parse Positions and Prices from table
        # | **出海成长** | 拼多多 (PDD) | 2,320 股 | $95.83 / $100 | **151.40 万 RMB** |
        table_pattern = r"\|\s*\*\*.*?\*\*\s*\|\s*.*? \((.*?)\)\s*\|\s*([\d,]+)\s*(?:股|份).*?\|\s*[\$¥A-Z]*([\d\.]+)\s*/"
        for match in re.finditer(table_pattern, content):
            code = match.group(1).strip()
            qty_str = match.group(2).replace(",", "")
            price_str = match.group(3)
            
            try:
                self._cache_positions[code] = float(qty_str)
                self._cache_prices[code] = float(price_str)
            except ValueError:
                pass
                
        # Parse Special fixed positions (e.g. SGOV, Funds out of table)
        m_sgov = re.search(r"\*\*SGOV .*?\*\*\s*.*?([\d,]+)\s*股\s*\|\s*现价\s*\$([\d\.]+)", content)
        if m_sgov:
            self._cache_positions["SGOV"] = float(m_sgov.group(1).replace(",", ""))
            self._cache_prices["SGOV"] = float(m_sgov.group(2))
            
        m_fund = re.search(r"\*\*公募底仓 006966.*?\*\*[：:]?\s*([\d,\.]+)\s*份\s*\|\s*最新净值\s*([\d\.]+)", content)
        if m_fund:
            self._cache_positions["006966"] = float(m_fund.group(1).replace(",", ""))
            self._cache_prices["006966"] = float(m_fund.group(2))
            self._cache_positions["FUND_006966"] = float(m_fund.group(1).replace(",", ""))
            self._cache_prices["FUND_006966"] = float(m_fund.group(2))
            
        # Cash
        m_cash = re.search(r"\*\*国内预留现金 \(RMB\)\*\*?[：:]?\s*([\d\.]+)\s*万", content)
        if m_cash:
            self._cache_positions["CASH_CNY"] = float(m_cash.group(1)) * 10000
            self._cache_prices["CASH_CNY"] = 1.0

        self._loaded = True

    def get_fx_rate(self, from_curr: str, to_curr: str, dt: date) -> float:
        self._load()
        if from_curr == to_curr:
            return 1.0
        key = f"{from_curr}_{to_curr}".upper()
        return self._cache_fx.get(key, 1.0)
        
    def get_price(self, asset_code: str, dt: date) -> Optional[float]:
        self._load()
        if asset_code == '600519': # Adjust for local code if it matches report text '600519' instead of some other standard
            pass
        return self._cache_prices.get(asset_code)

    def get_positions(self, dt: Optional[date] = None) -> Dict[str, float]:
        self._load()
        return self._cache_positions
