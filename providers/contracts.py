from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence


class Market(str, Enum):
    US = "US"
    CN_A = "CN_A"
    HK = "HK"
    MANUAL = "MANUAL"
    GLOBAL = "GLOBAL"
    UNKNOWN = "UNKNOWN"


class AssetType(str, Enum):
    EQUITY = "EQUITY"
    ETF = "ETF"
    FUND = "FUND"
    CASH = "CASH"
    FX = "FX"
    UNKNOWN = "UNKNOWN"


class DataCategory(str, Enum):
    PRICE = "PRICE"
    PRICE_BARS = "PRICE_BARS"
    FX = "FX"
    POSITIONS = "POSITIONS"
    PROFILE = "PROFILE"
    INCOME_STATEMENT = "INCOME_STATEMENT"
    BALANCE_SHEET = "BALANCE_SHEET"
    CASH_FLOW = "CASH_FLOW"
    KEY_METRICS = "KEY_METRICS"
    FINANCIAL_METRICS = "FINANCIAL_METRICS"
    LINE_ITEMS = "LINE_ITEMS"
    COMPANY_FACTS = "COMPANY_FACTS"
    MARKET_CAP = "MARKET_CAP"
    ANALYST_ESTIMATES = "ANALYST_ESTIMATES"
    VALUATION_DCF = "VALUATION_DCF"
    VALUATION_REVERSE_DCF = "VALUATION_REVERSE_DCF"


class ProviderStatus(str, Enum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    MISSING_CREDENTIAL = "MISSING_CREDENTIAL"
    DISABLED = "DISABLED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class DataRequest:
    category: DataCategory
    symbol: Optional[str] = None
    market: Market = Market.UNKNOWN
    asset_type: AssetType = AssetType.UNKNOWN
    currency: Optional[str] = None
    target_currency: Optional[str] = None
    as_of: Optional[date] = None
    period: str = "annual"
    limit: int = 5
    fields: Sequence[str] = field(default_factory=tuple)
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PriceQuery:
    symbol: str
    market: Market = Market.UNKNOWN
    asset_type: AssetType = AssetType.UNKNOWN
    as_of: Optional[date] = None
    currency_hint: Optional[str] = None


@dataclass(frozen=True)
class ProviderCapability:
    category: DataCategory
    markets: Sequence[Market] = field(default_factory=lambda: (Market.GLOBAL,))
    asset_types: Sequence[AssetType] = field(default_factory=lambda: (AssetType.UNKNOWN,))
    historical: bool = False
    requires_credentials: bool = False
    notes: str = ""

    def supports(self, request: DataRequest) -> bool:
        if self.category != request.category:
            return False
        if self.markets and Market.GLOBAL not in self.markets and request.market not in self.markets:
            return False
        if self.asset_types and AssetType.UNKNOWN not in self.asset_types and request.asset_type not in self.asset_types:
            return False
        return True


@dataclass
class ProviderHealth:
    provider_id: str
    status: ProviderStatus
    message: str = ""


@dataclass
class ProviderResult:
    ok: bool
    source: str
    data: Any = None
    as_of: Optional[date] = None
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None
    raw: Any = None

    @classmethod
    def success(cls, source: str, data: Any, as_of: Optional[date] = None, raw: Any = None, warnings: Optional[List[str]] = None) -> "ProviderResult":
        return cls(ok=True, source=source, data=data, as_of=as_of, raw=raw, warnings=warnings or [])

    @classmethod
    def failure(cls, source: str, error: str, warnings: Optional[List[str]] = None) -> "ProviderResult":
        return cls(ok=False, source=source, error=error, warnings=warnings or [])


def normalize_market(value: Optional[str]) -> Market:
    if not value:
        return Market.UNKNOWN
    normalized = value.strip().upper()
    mapping = {
        "美股": Market.US,
        "US": Market.US,
        "USA": Market.US,
        "A股": Market.CN_A,
        "CN_A": Market.CN_A,
        "ASHARE": Market.CN_A,
        "港股": Market.HK,
        "HK": Market.HK,
        "HONGKONG": Market.HK,
        "固收": Market.MANUAL,
        "预留": Market.MANUAL,
        "MANUAL": Market.MANUAL,
    }
    return mapping.get(normalized, Market.UNKNOWN)


def infer_market_from_symbol(symbol: Optional[str]) -> Market:
    value = str(symbol or "").strip().upper()
    if not value:
        return Market.UNKNOWN
    if value.endswith(".HK"):
        return Market.HK
    digits = "".join(ch for ch in value.replace("HK", "") if ch.isdigit())
    if value.isdigit() and len(value) == 6:
        if value.startswith("6") or value.startswith("0") or value.startswith("3"):
            return Market.CN_A
    if value.isdigit() and 4 <= len(value) <= 5:
        return Market.HK
    if digits and value.endswith("HK") and 4 <= len(digits) <= 5:
        return Market.HK
    if value.replace("-", "").replace(".", "").isalpha():
        return Market.US
    return Market.UNKNOWN


def infer_asset_type(symbol: Optional[str], market: Market = Market.UNKNOWN) -> AssetType:
    if not symbol:
        return AssetType.UNKNOWN
    upper = symbol.upper()
    if upper.startswith("CASH"):
        return AssetType.CASH
    if upper.startswith("FUND"):
        return AssetType.FUND
    if upper.endswith("ETF") or upper in {"SGOV"}:
        return AssetType.ETF
    if market in {Market.US, Market.CN_A, Market.HK}:
        return AssetType.EQUITY
    return AssetType.UNKNOWN