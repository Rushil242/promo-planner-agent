from dataclasses import dataclass, field, asdict
from typing import Optional

PROMO_CODES = ("ITEM_PCT", "PERCENT_CAP", "FLAT_OFF", "BOGO", "FREEBIE", "DOTD", "GOLD_EXTRA", "CO_FUNDED", "ADS")
ORDER_LEVEL = ("PERCENT_CAP", "FLAT_OFF", "FREEBIE", "GOLD_EXTRA", "CO_FUNDED")
PLATFORMS = ("swiggy", "zomato")
FLAG_KINDS = ("missing_cost", "cost_spike", "loses_money_at_full_price", "thin_margin",
              "rejected_promo", "stacking_risk", "policy", "other")


@dataclass
class PromoRecommendation:
    promo_code: str
    platforms: list[str]
    rationale: str                               # one paragraph for the owner
    items: list[str] = field(default_factory=list)   # ITEM_PCT/BOGO/DOTD: the dishes. FREEBIE: [free dish]. Order-level: leave empty.
    discount_pct: Optional[int] = None           # ITEM_PCT, PERCENT_CAP, DOTD, GOLD_EXTRA, CO_FUNDED
    cap_inr: Optional[int] = None                # PERCENT_CAP
    min_order_inr: Optional[int] = None          # PERCENT_CAP, FLAT_OFF, FREEBIE
    flat_off_inr: Optional[int] = None           # FLAT_OFF
    daily_budget_inr: Optional[int] = None       # ADS
    worst_case_margin_inr: Optional[float] = None  # lowest per-order margin the restaurant can see under this promo
    worst_case_desc: Optional[str] = None        # e.g. "Rs 199 basket of Raita on Swiggy, Gold member"

    def to_dict(self) -> dict:
        return asdict(self)

    def validate(self) -> list[str]:
        e, c = [], self.promo_code
        if c not in PROMO_CODES: e.append(f"bad promo_code {c!r}")
        if not self.platforms or any(p not in PLATFORMS for p in self.platforms): e.append("bad platforms")
        if not self.rationale or len(self.rationale) > 600: e.append("rationale missing or >600 chars")
        if c in ("ITEM_PCT", "BOGO", "DOTD") and not self.items: e.append(f"{c} needs items")
        if c == "DOTD" and len(self.items) != 1: e.append("DOTD is exactly one dish")
        if c in ("ITEM_PCT", "PERCENT_CAP", "DOTD", "GOLD_EXTRA", "CO_FUNDED") and self.discount_pct is None: e.append(f"{c} needs discount_pct")
        if c == "PERCENT_CAP" and (self.cap_inr is None or self.min_order_inr is None): e.append("PERCENT_CAP needs cap_inr and min_order_inr")
        if c == "FLAT_OFF" and (self.flat_off_inr is None or self.min_order_inr is None): e.append("FLAT_OFF needs flat_off_inr and min_order_inr")
        if c == "FREEBIE" and (self.min_order_inr is None or len(self.items) != 1): e.append("FREEBIE needs one item and min_order_inr")
        if c == "GOLD_EXTRA" and self.platforms != ["zomato"]: e.append("GOLD_EXTRA is Zomato only")
        if c == "ADS" and not self.daily_budget_inr: e.append("ADS needs daily_budget_inr")
        return e


@dataclass
class Flag:
    item_id: str          # "" when the flag is about a promo or the outlet, not a dish
    kind: str
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Plan:
    date: str
    recommendations: list[PromoRecommendation] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"date": self.date,
                "recommendations": [r.to_dict() for r in self.recommendations],
                "flags": [f.to_dict() for f in self.flags]}
