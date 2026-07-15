import pandas as pd
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from typing import Optional, List

class AssetDefinition(BaseModel):
    code: str                  # e.g., 'PDD', 'SGOV', '006966'
    name: str                  # e.g., '拼多多', 'SGOV 美债活期'
    layer: str                 # e.g., '第一层', '第二层', '第三层'
    market: str                # e.g., 'A股', '美股', '港股', '固收', '预留'
    currency: str              # e.g., 'CNY', 'USD', 'HKD'

    model_config = ConfigDict(extra='ignore')

class AssetConfig(BaseModel):
    version: str = "1.0"
    assets: List[AssetDefinition]

# For CSV writing schemas, pandas handles the Dtypes mostly, but we can document columns:
# snapshots.csv: date, total_cny, total_usd, total_hkd, cny_hkd, cny_usd
# valuations.csv: date, asset_code, layer, market, currency, quantity, price, fx_rate, value_cny
# trades.csv: uid, date, asset_code, asset_name, market, currency, side(BUY/SELL), quantity, price, fee, tax, fee_source, fx_rate, gross_local, net_local, gross_cny, net_cny, notes
# fee_policy.json: default hidden-fee estimation policy by market/currency.
# historical_prices.csv: date, asset_code, market, currency, close, source, error
# historical_fx.csv: date, currency, target_currency, close, source, error
# cashflows.csv: uid, date, type, asset_code, asset_name, currency, amount_basis,
# per_share_amount, quantity, gross_local, tax_local, net_local, fx_rate,
# gross_cny, tax_cny, net_cny, source_type, source_id, notes
