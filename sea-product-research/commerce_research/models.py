"""Transport-independent records. Money uses exact decimal strings."""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol


@dataclass(frozen=True)
class MarketProfile:
    code: str
    currency: str
    locale: str
    timezone: str
    delivery_context: Dict[str, Any] = field(default_factory=dict)
    origin: str = ""


@dataclass
class CapturedPage:
    target: str
    requested_url: str
    final_url: str
    html: str
    captured_at: str
    source: str
    http_status: Optional[int] = None
    evidence_id: str = ""
    evidence_path: str = ""
    screenshot: Optional[bytes] = field(default=None, repr=False)
    screenshot_path: str = ""
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    responses: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    responses_path: str = ""
    responses_sha256: str = ""
    html_sha256: str = ""


@dataclass
class Variant:
    sku_id: str
    name: Optional[str] = None
    attributes: Dict[str, str] = field(default_factory=dict)
    attribute_pairs: List[Dict[str, Any]] = field(default_factory=list)
    price: Optional[str] = None
    original_price: Optional[str] = None
    currency: Optional[str] = None
    price_source: Optional[str] = None
    available_quantity: Optional[int] = None
    stock_available: Optional[bool] = None
    stock_source: Optional[str] = None
    sku_status_raw: Any = None
    stock_status_raw: Any = None
    sold_count: Optional[int] = None
    sold_count_scope: Optional[str] = None
    package_weight_g: Optional[str] = None
    package_length_cm: Optional[str] = None
    package_width_cm: Optional[str] = None
    package_height_cm: Optional[str] = None
    is_pre_order: Optional[bool] = None
    purchase_verified: bool = False
    warnings: List[str] = field(default_factory=list)
    raw_price: Any = None
    price_divisor: Optional[str] = None
    shipping_quotes: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class Snapshot:
    product_id: str
    title: Optional[str]
    observed_market: Optional[str]
    currency: Optional[str]
    product_min_price: Optional[str]
    product_sold_count: Optional[int]
    variants: List[Variant]
    evidence: CapturedPage
    warnings: List[str] = field(default_factory=list)
    shop_id: Optional[str] = None
    product_sold_count_raw: Any = None
    research_fields: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Selection:
    status: str
    reasons: List[str] = field(default_factory=list)


class Source(Protocol):
    """One session per worker; browser objects never cross threads."""
    def __enter__(self) -> "Source": ...
    def __exit__(self, *args: Any) -> None: ...
    def capture(self, target: str, market: MarketProfile) -> CapturedPage: ...


class Adapter(Protocol):
    def parse(self, page: CapturedPage) -> Snapshot: ...


class Selector(Protocol):
    def select(self, snapshot: Snapshot, variant: Variant) -> Selection: ...


class Discoverer(Protocol):
    def discover(self, job: Any) -> List[str]: ...
