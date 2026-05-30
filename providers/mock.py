from datetime import date, timedelta
from typing import Optional
from providers.base import PriceProvider, FXProvider
import pandas as pd
from pathlib import Path

class MockPricingProvider(PriceProvider, FXProvider):
    """
    Mocks historical pricing and FX rates for Equities for the purpose of back-filling/tracking per week.
    In real app, this would use Tushare/FMP.
    """
    def __init__(self, cache_file: str | Path):
        self.cache_file = Path(cache_file)
        self._cache_df = None
        self._load_cache()
        
    def _load_cache(self):
        if self.cache_file.exists():
            self._cache_df = pd.read_csv(self.cache_file)
            self._cache_df['date'] = pd.to_datetime(self._cache_df['date']).dt.date
        else:
            self._cache_df = pd.DataFrame(columns=['date', 'asset_code', 'price', 'usd_cny', 'hkd_cny'])

    def _save_cache(self):
        self._cache_df.to_csv(self.cache_file, index=False)

    def _mock_fetch(self, asset_code: str, dt: date):
        # Mock logic: generate a fake price around a base line based on asset_code
        # To simulate historical volatility.
        base_prices = {
            "PDD": 100.0,
            "BTG": 5.0,
            "0700.HK": 450.0,
            "600519": 1300.0,
            "TME": 9.0
        }
        base_price = base_prices.get(asset_code, 10.0)
        # simplistic mock randomness based on sum of date parts
        randomness = ((dt.year + dt.month + dt.day) % 20 - 10) / 100.0 
        price = base_price * (1 + randomness)
        
        fx_usd = 7.0 + ((dt.year + dt.month + dt.day) % 10 - 5) / 100.0
        fx_hkd = 0.9 + ((dt.year + dt.month + dt.day) % 10 - 5) / 100.0

        new_row = {
            'date': dt,
            'asset_code': asset_code,
            'price': round(price, 2),
            'usd_cny': round(fx_usd, 4),
            'hkd_cny': round(fx_hkd, 4)
        }
        self._cache_df = pd.concat([self._cache_df, pd.DataFrame([new_row])], ignore_index=True)
        self._save_cache()
        return new_row

    def _get_row(self, asset_code: str, dt: date):
        if self._cache_df is not None and not self._cache_df.empty:
            match = self._cache_df[(self._cache_df['date'] == dt) & (self._cache_df['asset_code'] == asset_code)]
            if not match.empty:
                return match.iloc[0]
        return self._mock_fetch(asset_code, dt)

    def get_price(self, asset_code: str, dt: date) -> Optional[float]:
        row = self._get_row(asset_code, dt)
        return row['price']
        
    def get_fx_rate(self, from_curr: str, to_curr: str, dt: date) -> float:
        if from_curr == to_curr: return 1.0
        row = self._get_row("MOCK_FX", dt) # Just use a dummy code to get the day's FX
        if from_curr == "USD" and to_curr == "CNY":
            return row['usd_cny']
        if from_curr == "HKD" and to_curr == "CNY":
            return row['hkd_cny']
        return 1.0
