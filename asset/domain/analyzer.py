import pandas as pd
from datetime import date

from storage.manager import StorageManager
from providers.contracts import AssetType, DataCategory, DataRequest, Market, infer_asset_type, normalize_market
from providers.registry import registry

class AssetAnalyzer:
    def __init__(self, storage: StorageManager):
        self.storage = storage

    def update_valuation(self, dt: date):
        """
        Runs the valuation for a given date.
        Uses ReportProvider for general/base properties and MockPricingProvider for equities.
        """
        config = self.storage.load_config()
        
        positions_result = registry.fetch(DataRequest(category=DataCategory.POSITIONS, market=Market.GLOBAL, as_of=dt))
        if positions_result.ok:
            positions = positions_result.data
        else:
            print(f"[ProviderRegistry] positions fallback: {positions_result.error}")
            positions = registry.get_positions_provider("report").get_positions(dt)
        
        val_rows = []
        total_cny_value = 0.0
        
        for asset in config.assets:
            qty = positions.get(asset.code, 0.0)
            
            market = normalize_market(asset.market)
            asset_type = infer_asset_type(asset.code, market)
            price_result = registry.fetch(DataRequest(
                category=DataCategory.PRICE,
                symbol=asset.code,
                market=market,
                asset_type=asset_type,
                currency=asset.currency,
                as_of=dt,
            ))
            if price_result.ok:
                price = float(price_result.data)
            else:
                print(f"[ProviderRegistry] price missing for {asset.code}: {price_result.error}")
                price = 0.0

            if asset.currency != "CNY":
                fx_result = registry.fetch(DataRequest(
                    category=DataCategory.FX,
                    market=Market.GLOBAL,
                    asset_type=AssetType.FX,
                    currency=asset.currency,
                    target_currency="CNY",
                    as_of=dt,
                ))
                if fx_result.ok:
                    fx_rate = float(fx_result.data)
                else:
                    print(f"[ProviderRegistry] FX fallback for {asset.currency}/CNY: {fx_result.error}")
                    fx_rate = 1.0
            else:
                fx_rate = 1.0
                
            value_cny = qty * price * fx_rate
            total_cny_value += value_cny
            
            val_rows.append({
                "date": dt,
                "asset_code": asset.code,
                "layer": asset.layer,
                "market": asset.market,
                "currency": asset.currency,
                "quantity": qty,
                "price": price,
                "fx_rate": fx_rate,
                "value_cny": round(value_cny, 2)
            })
            
        val_df = pd.DataFrame(val_rows)
        self.storage.save_valuations(val_df)
        
        snap_df = pd.DataFrame([{
            "date": dt,
            "total_cny": round(total_cny_value, 2)
        }])
        self.storage.save_snapshots(snap_df)
        
        return val_df

    def get_layer_trends(self) -> pd.DataFrame:
        """Returns time series of summed value_cny grouped by date and layer"""
        if not self.storage.valuations_path.exists():
            return pd.DataFrame()
            
        df = pd.read_csv(self.storage.valuations_path)
        if df.empty:
            return df
            
        trend = df.groupby(["date", "layer"])["value_cny"].sum().reset_index()
        # Keep melted format for better Gradio Plotting
        return trend
