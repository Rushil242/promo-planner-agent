"""
Promo planner for Bombay Tiffin Co.: `plan(date) -> Plan`.

Who decides what
  * Code decides everything that touches money: margins, worst-case baskets, Gold stacking, which promos run
    and with which parameters, and every flag. All of it is deterministic and is checked again before returning.
  * The model writes only the owner-facing rationale for each promo. It works from a facts packet that the code
    builds, and it cannot add, drop or change a promo or a flag. Its output is validated (shape, length, and
    every rupee or % figure must come from the packet). Anything that fails gets one repair turn, then a
    rationale written by code. The plan is always valid, with or without an API key.

Run:  python -m promo.plan 03/12/2026     (JSON on stdout, a trace of what happened on stderr)
      python check.py 03/12/2026
"""
from __future__ import annotations

import csv
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .llm import chat, is_mock
from .models import FLAG_KINDS, Flag, Plan, PromoRecommendation

DATA = Path(__file__).resolve().parent.parent / "data"

# ---------------------------------------------------------------------------------------------------------------
# Judgement calls, kept in one place so they are easy to see and change.
# ---------------------------------------------------------------------------------------------------------------
SAFETY_BUFFER_INR = 5.0         # every worst case must clear the owner's floor by this much, not just touch it
SPIKE_FLAG_PCT = 15.0           # flag a dish whose cost rose this much since the previous day with data
SPIKE_EXCLUDE_PCT = 30.0        # ...and keep it out of today's promos if it rose this much (price still moving)
THIN_MARGIN_PCT = 15.0          # flag dishes whose full-price margin is below this share of the price
HERO_CATEGORIES = ("Biryani", "Curry", "Rice", "Dessert", "Soup")   # dishes people search for; we discount these
FREEBIE_CATEGORIES = ("Dessert", "Sides", "Bread")
TOP_SELLER_MAX_DISCOUNT_PCT = 30   # the best-seller sells anyway; a deep cut mostly gives away margin
MIN_ITEM_PCT_DISHES = 2         # a one-dish strike-through is what Deal of the Day is for
MAX_BOGO_DISHES = 2
ADS_TEST_BUDGET_INR = 300       # a small, readable test on one platform
ADS_INCREMENTAL_SHARE = 0.75    # assume only 3 in 4 ad-driven orders are truly extra
GOLD_MIN_BASKET_INR = 199       # Gold applies to any basket; same assumption as check.py
MAX_LLM_CALLS = 2               # first attempt + one repair turn, then fall back to code-written text
LLM_MAX_TOKENS = 2048           # the wrapper's default (1024) can cut a multi-promo reply mid-JSON
RATIONALE_TARGET_CHARS = 550    # we ask for this; models.py hard limit is 600


def log(msg: str) -> None:
    print(f"[plan] {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------------------------------------------
# 1. Data
# ---------------------------------------------------------------------------------------------------------------
def _read_csv(name: str) -> list[dict]:
    with open(DATA / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _day(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%d/%m/%Y")


TERMS = json.loads((DATA / "platform_terms.json").read_text(encoding="utf-8"))
POLICY = TERMS["restaurant_policy"]
FLOOR = POLICY["min_contribution_margin_pct_after_promo"] / 100.0
PT = {p["code"]: p for p in TERMS["promo_types"]}
FEE = {k: (v["commission_pct"] + v["payment_gateway_pct"]) / 100.0 for k, v in TERMS["platforms"].items()}
PLATS = tuple(FEE)
NEVER = set(POLICY["never_discount"])
MAX_ITEMS = POLICY["max_items_in_one_promo"]


@dataclass
class Ctx:
    date: str
    prev_date: str | None          # previous date in the data (for spikes and "what changed")
    menu: dict
    costs: dict                    # item -> today's food cost, or None if missing
    worst_costs: dict              # item -> cost used for worst cases: today's, else the last known
    last_known: dict               # item -> (cost, date) most recent before today
    notes: dict                    # item -> data note for today (e.g. why a cost is missing)
    units_per_day: dict            # (item, platform) -> November average units per day
    sku: dict                      # (date, sku) -> price per unit
    sku_unit: dict
    recipes: dict                  # item -> [(sku, qty)]


def load_ctx(date: str) -> Ctx:
    try:
        day = _day(date)
    except ValueError:
        raise ValueError(f"date must look like 03/12/2026, got {date!r}") from None
    by_date: dict[str, dict] = defaultdict(dict)
    notes = {}
    for r in _read_csv("item_costs_by_day.csv"):
        by_date[r["date"]][r["item_id"]] = float(r["food_cost"]) if r["food_cost"].strip() else None
        if r["date"] == date and (r.get("note") or "").strip():
            notes[r["item_id"]] = r["note"].strip()
    if date not in by_date:
        raise ValueError(f"no cost data for {date}; available: {', '.join(sorted(by_date, key=_day))}")
    earlier = sorted((d for d in by_date if _day(d) < day), key=_day)
    menu = {r["item_id"]: r for r in _read_csv("menu.csv")}
    costs = {i: by_date[date].get(i) for i in menu}
    last_known = {}
    for i in menu:
        for d in reversed(earlier):
            if by_date[d].get(i) is not None:
                last_known[i] = (by_date[d][i], d)
                break
    worst_costs = {i: (c if c is not None else last_known.get(i, (None,))[0]) for i, c in costs.items()}

    sales = _read_csv("sales_last_30_days.csv")
    n_days = len({r["date"] for r in sales}) or 1
    units: dict = defaultdict(float)
    for r in sales:
        units[(r["item_id"], r["platform"])] += int(r["units_sold"]) / n_days

    sku, sku_unit = {}, {}
    for r in _read_csv("sku_purchases.csv"):
        sku[(r["Date"], r["Item Name"])] = float(r["Item Price"])
        sku_unit[r["Item Name"]] = r["Unit"].lower()
    recipes: dict = defaultdict(list)
    for r in _read_csv("recipes.csv"):
        recipes[r["item_id"]].append((r["sku_name"], float(r["qty_in_sku_unit"])))

    return Ctx(date, earlier[-1] if earlier else None, menu, costs, worst_costs, last_known, notes,
               dict(units), sku, sku_unit, dict(recipes))


def price(ctx: Ctx, i: str) -> float:
    return float(ctx.menu[i]["menu_price"])


def name(ctx: Ctx, i: str) -> str:
    return ctx.menu[i]["name"]


def r1(x: float) -> float:
    return round(x, 1) + 0.0          # + 0.0 turns -0.0 into 0.0


# ---------------------------------------------------------------------------------------------------------------
# 2. Economics. Same formulas as check.py, evaluated for the whole plan at once (stacking-aware).
# ---------------------------------------------------------------------------------------------------------------
def full_margin(ctx: Ctx, i: str, plat: str, cost: float | None = None) -> float:
    c = ctx.worst_costs[i] if cost is None else cost
    return price(ctx, i) * (1 - FEE[plat]) - c


def thinnest(ctx: Ctx, plat: str, item_disc: dict, bogo: frozenset = frozenset()) -> tuple[str, float]:
    """Dish with the highest food-cost ratio that still makes money at its (item-discounted) price.
    Two deliberate differences from check.py, both more cautious:
      * a dish with a missing cost today is NOT skipped: we use its last known cost;
      * a BOGO dish also counts as 2 x cost over one paid price (a basket of BOGO pairs)."""
    best = None
    for i, c in ctx.worst_costs.items():
        if c is None or i in NEVER:
            continue
        p = price(ctx, i) * (1 - item_disc.get(i, 0) / 100.0)
        for cost in ((c, 2 * c) if i in bogo else (c,)):
            if p * (1 - FEE[plat]) - cost <= 0:
                continue
            if best is None or cost / p > best[1]:
                best = (i, cost / p)
    return best


@dataclass
class Eval:
    worst: float | None            # lowest per-order margin under this promo (None for ADS)
    desc: str
    ok: bool
    problem: str                   # first case below floor + buffer, in words
    short: str = ""                # the same, compact: "Rs 499 basket of Butter Chicken on Swiggy: Rs 2.4"


def _gold_of(recs: list[dict]) -> int:
    return max([r["discount_pct"] for r in recs if r["promo_code"] == "GOLD_EXTRA"] or [0])


def _item_disc(recs: list[dict]) -> dict:
    d: dict = {}
    for r in recs:
        if r["promo_code"] in ("ITEM_PCT", "DOTD"):
            for i in r["items"]:
                d[i] = max(d.get(i, 0), r["discount_pct"])
    return d


def order_discount(r: dict, mov: float) -> float:
    c = r["promo_code"]
    if c == "PERCENT_CAP":
        return min(mov * r["discount_pct"] / 100.0, r["cap_inr"])
    if c == "FLAT_OFF":
        return float(r["flat_off_inr"])
    return 0.0


def evaluate(ctx: Ctx, recs: list[dict]) -> list[Eval]:
    item_disc, gold = _item_disc(recs), _gold_of(recs)
    bogo = frozenset(i for r in recs if r["promo_code"] == "BOGO" for i in r["items"])
    return [_eval_one(ctx, r, item_disc, gold, bogo) for r in recs]


def _eval_one(ctx: Ctx, r: dict, item_disc: dict, gold: int, bogo: frozenset = frozenset()) -> Eval:
    c = r["promo_code"]
    if c == "ADS":
        ok = r["daily_budget_inr"] <= POLICY["max_ad_spend_per_day_inr"]
        return Eval(None, "", ok, "" if ok else "over the daily ad cap")
    if c == "CO_FUNDED":
        return Eval(None, "", False, "outlet rating below the co-funding bar")
    cases = []                                     # (margin, floor, description)
    for plat in r["platforms"]:
        g = gold if plat == "zomato" else 0
        gtxt = f" + Gold {g}%" if g else ""
        if c in ("ITEM_PCT", "DOTD"):
            for i in r["items"]:
                paid = price(ctx, i) * (1 - r["discount_pct"] / 100.0) * (1 - g / 100.0)
                cases.append((paid * (1 - FEE[plat]) - ctx.worst_costs[i], FLOOR * paid, f"{name(ctx, i)} on {plat.capitalize()}{gtxt}"))
        elif c == "BOGO":
            for i in r["items"]:
                paid = price(ctx, i) * (1 - g / 100.0)
                cases.append((paid * (1 - FEE[plat]) - 2 * ctx.worst_costs[i], FLOOR * paid, f"BOGO {name(ctx, i)} on {plat.capitalize()}{gtxt}"))
        else:                                       # order-level: worst basket = the thinnest dish, at the threshold
            it, ratio = thinnest(ctx, plat, item_disc, bogo)
            stale = "" if ctx.costs[it] is not None else f" (cost unknown today: last known Rs {ctx.worst_costs[it]:g})"
            if c == "GOLD_EXTRA":
                baskets, gtxt = [GOLD_MIN_BASKET_INR], ""
            else:
                baskets = [r["min_order_inr"]]
                # If the cap is not reached at the threshold, the % keeps growing up to cap/pct; check that basket too.
                if c == "PERCENT_CAP" and r["cap_inr"] * 100.0 / r["discount_pct"] > r["min_order_inr"]:
                    baskets.append(r["cap_inr"] * 100.0 / r["discount_pct"])
            for mov in baskets:
                disc = (mov * r["discount_pct"] / 100.0 if c == "GOLD_EXTRA" else order_discount(r, mov) + mov * g / 100.0)
                m = (mov - disc) * (1 - FEE[plat]) - mov * ratio
                if c == "FREEBIE":
                    m -= ctx.worst_costs[r["items"][0]]
                cases.append((m, FLOOR * mov, f"Rs {mov:.0f} basket of {name(ctx, it)} on {plat.capitalize()}{gtxt}{stale}"))
    worst = min(cases, key=lambda x: x[0])
    bad = [x for x in cases if x[0] < x[1] + SAFETY_BUFFER_INR]
    problem = "" if not bad else (f"{bad[0][2]} would keep only Rs {bad[0][0]:.1f}, below the Rs {bad[0][1] + SAFETY_BUFFER_INR:.2f} "
                                  f"minimum ({FLOOR * 100:g}% floor + Rs {SAFETY_BUFFER_INR:g} buffer)")
    short = "" if not bad else f"{bad[0][2]}: Rs {bad[0][0]:.1f}"
    return Eval(worst[0], worst[2], not bad, problem, short)


def all_ok(ctx: Ctx, recs: list[dict]) -> bool:
    return all(e.ok for e in evaluate(ctx, recs))


def first_problem(ctx: Ctx, recs: list[dict]) -> str:
    return next((e.problem for e in evaluate(ctx, recs) if not e.ok), "")


def mix_food_cost_ratio(ctx: Ctx, plat: str) -> float:
    rev = fc = 0.0
    for i in ctx.menu:
        u, c = ctx.units_per_day.get((i, plat), 0), ctx.worst_costs[i]
        if c is not None:
            rev += u * price(ctx, i)
            fc += u * c
    return fc / rev


def typical_order_margin(ctx: Ctx, plat: str, recs: list[dict] = ()) -> float:
    """Margin on an average-size order with November's dish mix, after today's order offer if that order qualifies."""
    aov = TERMS["platforms"][plat]["avg_order_value_inr"]
    offer = next((r for r in recs if r["promo_code"] in ("PERCENT_CAP", "FLAT_OFF") and plat in r["platforms"]
                  and aov >= r["min_order_inr"]), None)
    disc = order_discount(offer, aov) if offer else 0.0
    return (aov - disc) * (1 - FEE[plat]) - aov * mix_food_cost_ratio(ctx, plat)


# ---------------------------------------------------------------------------------------------------------------
# 3. Flags about the data (missing, spiked, loss-making, thin)
# ---------------------------------------------------------------------------------------------------------------
def cost_drivers(ctx: Ctx, i: str, since: str) -> str:
    parts = []
    for sku_name, qty in ctx.recipes.get(i, []):
        a, b = ctx.sku.get((since, sku_name)), ctx.sku.get((ctx.date, sku_name))
        if a is None or b is None or a == b:
            continue
        parts.append((qty * (b - a), f"{sku_name.lower()} Rs {a:g}->{b:g}/{ctx.sku_unit[sku_name]} ({qty * (b - a):+.1f})"))
    parts.sort(key=lambda x: -abs(x[0]))
    return ", ".join(p for _, p in parts[:3])


def data_flags(ctx: Ctx) -> tuple[list[Flag], set, dict]:
    """Returns (flags, dishes excluded from promos today, {dish: % change})."""
    flags, excluded, spikes = [], set(), {}
    for i in ctx.menu:
        c, (pc, pd) = ctx.costs[i], ctx.last_known.get(i, (None, None))
        if c is None:
            excluded.add(i)
            last = f"last known Rs {pc:g} on {pd}" if pc is not None else "no earlier cost either"
            flags.append(Flag(i, "missing_cost", f"{name(ctx, i)}: no food cost on {ctx.date} (data note: "
                              f"{ctx.notes.get(i, 'none')}); {last}. Not discounted today; worst baskets assume the last known cost."))
        elif pc:
            chg = (c / pc - 1) * 100
            if chg >= SPIKE_FLAG_PCT:
                spikes[i] = chg
                out = chg >= SPIKE_EXCLUDE_PCT
                if out:
                    excluded.add(i)
                flags.append(Flag(i, "cost_spike", f"{name(ctx, i)} cost Rs {pc:g} -> Rs {c:g} ({chg:+.0f}% vs {pd}); "
                                  f"drivers: {cost_drivers(ctx, i, pd) or 'n/a'}."
                                  + (" Kept out of promos today." if out else " Still safe to promote; re-check tomorrow.")))
        cost = c if c is not None else pc
        if cost is None:
            continue
        basis = "" if c is not None else " (at last known cost)"
        worst_plat = min(PLATS, key=lambda p: full_margin(ctx, i, p, cost))
        m = full_margin(ctx, i, worst_plat, cost)
        if m <= 0:
            be = cost / (1 - FEE[worst_plat])
            fl = cost / (1 - FEE[worst_plat] - FLOOR)
            flags.append(Flag(i, "loses_money_at_full_price", f"{name(ctx, i)} costs Rs {cost:g} to make and sells for "
                              f"Rs {price(ctx, i):g}: Rs {m:.1f} per order on {worst_plat} before any discount{basis}. "
                              f"Break-even price Rs {be:.0f}; Rs {fl:.0f} to clear the {FLOOR * 100:g}% floor. Reprice or pause it."))
        elif m < THIN_MARGIN_PCT / 100 * price(ctx, i):
            extra = " Never discounted (owner policy)." if i in NEVER else ""
            if all(thinnest(ctx, p, {})[0] == i for p in PLATS):
                extra += " It is the thinnest dish that still makes money, so it sets the worst basket for every order offer."
            flags.append(Flag(i, "thin_margin", f"{name(ctx, i)} keeps only Rs {m:.1f} ({m / price(ctx, i) * 100:.0f}% of price) "
                              f"on {worst_plat} at full price{basis}.{extra}"))
    return flags, excluded, spikes


# ---------------------------------------------------------------------------------------------------------------
# 4. Optimiser: pick order-level offers first, then fit dish-level offers under them, score the whole plan.
# ---------------------------------------------------------------------------------------------------------------
def visibility(r: dict) -> float:
    vs = PT[r["promo_code"]]["visibility_score"]
    per = vs[str(r["discount_pct"])] if isinstance(vs, dict) else vs
    return per * len(r["platforms"])


def _rec(code: str, platforms, items=(), **kw) -> dict:
    return dict(promo_code=code, platforms=list(platforms), items=list(items), **kw)


def order_options(ctx: Ctx, plat: str, base: list[dict]) -> list[dict | None]:
    """For each min-order threshold: the most generous safe PERCENT_CAP (every allowed % x cap is tried; the most
    rupees off at the threshold wins; on a tie the smaller % and cap, so the headline is not "60% off" for a Rs 50
    discount) and the biggest safe FLAT_OFF."""
    opts: list = [None]
    pc = PT["PERCENT_CAP"]
    for mov in pc["allowed_min_order_inr"]:
        best = None
        for pct in pc["allowed_discounts_pct"]:
            for cap in pc["allowed_caps_inr"]:
                r = _rec("PERCENT_CAP", [plat], discount_pct=pct, cap_inr=cap, min_order_inr=mov)
                if all_ok(ctx, base + [r]):
                    k = (min(mov * pct / 100.0, cap), -pct, -cap)
                    if best is None or k > best[0]:
                        best = (k, r)
        if best:
            opts.append(best[1])
    fo = PT["FLAT_OFF"]
    for mov in fo["allowed_min_order_inr"]:
        best = None
        for off in fo["allowed_flat_off_inr"]:
            r = _rec("FLAT_OFF", [plat], flat_off_inr=off, min_order_inr=mov)
            if all_ok(ctx, base + [r]):
                best = r
        if best:
            opts.append(best)
    return opts


def fill_dish_offers(ctx: Ctx, recs: list[dict], eligible: list[str], top: str) -> list[dict]:
    recs, used = list(recs), set()
    both = PLATS
    # Deal of the Day: visibility is a flat 5 whatever the %, so use the shallowest % and the dish that keeps most.
    for pct in sorted(PT["DOTD"]["allowed_discounts_pct"]):
        cands = []
        for i in eligible:
            r = _rec("DOTD", both, [i], discount_pct=pct)
            ev = evaluate(ctx, recs + [r])
            if all(e.ok for e in ev):
                cands.append((ev[-1].worst, i, r))
        if cands:
            cands.sort(key=lambda x: (-x[0], x[1]))
            recs.append(cands[0][2])
            used.add(cands[0][1])
            break
    # BOGO: dishes cheap enough to give a second one away.
    b = [i for i in eligible if i not in used and all_ok(ctx, recs + [_rec("BOGO", both, [i])])]
    b.sort(key=lambda i: (-min(full_margin(ctx, i, p) - ctx.worst_costs[i] for p in both), i))
    b = b[:MAX_BOGO_DISHES]
    while b and not all_ok(ctx, recs + [_rec("BOGO", both, b)]):
        b.pop()
    if b:
        recs.append(_rec("BOGO", both, b))
        used |= set(b)
    # Item-level %: deepest % where enough hero dishes pass with everything above in place.
    best = None
    for pct in sorted(PT["ITEM_PCT"]["allowed_discounts_pct"], reverse=True):
        its = [i for i in eligible if i not in used and not (i == top and pct > TOP_SELLER_MAX_DISCOUNT_PCT)
               and all_ok(ctx, recs + [_rec("ITEM_PCT", both, [i], discount_pct=pct)])][:MAX_ITEMS]
        # Dishes can pass alone and still break each other's worst basket: drop the thinnest until the set passes.
        while len(its) >= MIN_ITEM_PCT_DISHES and not all_ok(ctx, recs + [_rec("ITEM_PCT", both, its, discount_pct=pct)]):
            its.remove(max(its, key=lambda i: ctx.worst_costs[i] / (price(ctx, i) * (1 - pct / 100))))
        if len(its) >= MIN_ITEM_PCT_DISHES:
            cand = recs + [_rec("ITEM_PCT", both, its, discount_pct=pct)]
            key = (sum(visibility(r) for r in cand), sum(e.worst or 0 for e in evaluate(ctx, cand)))
            if best is None or key > best[0]:
                best = (key, cand)
    return best[1] if best else recs


def choose_ads(ctx: Ctx, recs: list[dict]) -> tuple[dict | None, list[str]]:
    """Test budget on the cheapest platform per ad-won order, if it plausibly pays back. Returns (rec, notes)."""
    ads, notes, scored = PT["ADS"], [], []
    conv = ads["assumed_click_to_order_pct"] / 100.0
    for plat in PLATS:
        cpc = ads["cpc_inr"][plat]
        exp_orders = ADS_TEST_BUDGET_INR / cpc * conv
        tom = typical_order_margin(ctx, plat, recs)
        be = ADS_TEST_BUDGET_INR / tom
        scored.append((cpc / conv, plat, exp_orders, be, tom))
    scored.sort()
    pick = None
    for cost_per_order, plat, exp_orders, be, tom in scored:
        if pick is None and be <= exp_orders * ADS_INCREMENTAL_SHARE:
            pick = _rec("ADS", [plat], daily_budget_inr=ADS_TEST_BUDGET_INR)
        else:
            notes.append(f"ADS on {plat}: an ad-won order costs Rs {cost_per_order:.1f} (CPC Rs {ads['cpc_inr'][plat]:g} at "
                         f"{ads['assumed_click_to_order_pct']:g}% conversion)" + (
                             "; we test one platform at a time, the cheaper one, so the result is readable." if pick else
                             f"; at Rs {tom:.0f} margin on a typical order after today's offer, break-even is {be:.1f} orders "
                             f"vs {exp_orders * ADS_INCREMENTAL_SHARE:.1f} likely extra orders ({exp_orders:.1f} expected, "
                             f"{ADS_INCREMENTAL_SHARE:.0%} assumed truly new). Not worth it today."))
    return pick, notes


@dataclass
class Core:
    ctx: Ctx
    recs: list[dict]
    evals: list[Eval]
    flags: list[Flag]
    excluded: set
    spikes: dict
    eligible: list[str]
    top: str
    ads_notes: list[str]


def plan_core(date: str) -> Core:
    """Everything except the model: the chosen promos, their worst cases, and all flags."""
    ctx = load_ctx(date)
    flags, excluded, spikes = data_flags(ctx)
    eligible = [i for i in sorted(ctx.menu) if i not in excluded and i not in NEVER
                and ctx.menu[i]["category"] in HERO_CATEGORIES and all(full_margin(ctx, i, p) > 0 for p in PLATS)]
    hero_sales = {i: sum(ctx.units_per_day.get((i, p), 0) for p in PLATS) for i in ctx.menu if ctx.menu[i]["category"] in HERO_CATEGORIES}
    top = max(hero_sales, key=hero_sales.get)

    best = None
    for gold in [0] + PT["GOLD_EXTRA"]["allowed_discounts_pct"]:
        base = [_rec("GOLD_EXTRA", ["zomato"], discount_pct=gold)] if gold else []
        if base and not all_ok(ctx, base):
            continue
        for sw in order_options(ctx, "swiggy", base):
            for zo in order_options(ctx, "zomato", base):
                recs = base + [r for r in (sw, zo) if r]
                if not all_ok(ctx, recs):
                    continue
                recs = fill_dish_offers(ctx, recs, eligible, top)
                offers = [r for r in recs if r["promo_code"] in ("PERCENT_CAP", "FLAT_OFF")]
                # Rupees given away on an average-size order: an offer every usual order qualifies for is a price cut on
                # orders the outlet already gets. Visibility points are the same, so the cheaper one wins.
                typical_cost = sum(order_discount(r, aov) for r in offers
                                   if (aov := TERMS["platforms"][r["platforms"][0]]["avg_order_value_inr"]) >= r["min_order_inr"])
                reach = -sum(r["min_order_inr"] for r in offers)
                # visibility; then no Gold (fewer stacking paths); then less given away on a typical order; then lower
                # thresholds (more customers can reach them); then the higher total worst-case margin
                key = (sum(visibility(r) for r in recs), -gold, -typical_cost, reach,
                       sum(e.worst or 0 for e in evaluate(ctx, recs)))
                if best is None or key > best[0]:
                    best = (key, recs)
    recs = best[1] if best else []
    ad, ads_notes = choose_ads(ctx, recs)
    if ad:
        recs.append(ad)
    order = {c: n for n, c in enumerate(("DOTD", "ITEM_PCT", "BOGO", "PERCENT_CAP", "FLAT_OFF", "FREEBIE", "GOLD_EXTRA", "ADS"))}
    recs.sort(key=lambda r: (order[r["promo_code"]], r["platforms"]))
    evals = evaluate(ctx, recs)
    assert all(e.ok for e in evals), "optimiser produced an unsafe plan"   # cannot happen; belt and braces
    core = Core(ctx, recs, evals, flags, excluded, spikes, eligible, top, ads_notes)
    core.flags = flags + review_flags(core)
    return core


# ---------------------------------------------------------------------------------------------------------------
# 4b. Flags about the plan: interactions we avoided, and promos we chose not to run (with the number that decided it)
# ---------------------------------------------------------------------------------------------------------------
def _with(recs: list[dict], code: str, **changes) -> list[dict]:
    return [dict(r, **changes) if r["promo_code"] == code else r for r in recs]


def review_flags(core: Core) -> list[Flag]:
    ctx, recs, out = core.ctx, core.recs, []
    codes = {r["promo_code"] for r in recs}
    item_pct = next((r for r in recs if r["promo_code"] == "ITEM_PCT"), None)
    used = {i for r in recs for i in r["items"]}

    # Dishes that pass on their own but would break another promo's worst basket (the stacking trap).
    if item_pct:
        for i in core.eligible:
            if i in used or (i == core.top and item_pct["discount_pct"] > TOP_SELLER_MAX_DISCOUNT_PCT):
                continue
            trial = _with(recs, "ITEM_PCT", items=item_pct["items"] + [i])
            evs = evaluate(ctx, trial)
            others = [e for r, e in zip(trial, evs) if not e.ok and r["promo_code"] != "ITEM_PCT"]
            if others:
                paid = price(ctx, i) * (1 - item_pct["discount_pct"] / 100)
                out.append(Flag(i, "stacking_risk", f"{name(ctx, i)} would pass {item_pct['discount_pct']}% off on its own, but its food cost "
                                f"would then be {ctx.worst_costs[i] / paid * 100:.0f}% of the price, making it the worst basket: "
                                f"{others[0].problem}. Left out."))
    # A dish that loses money at full price is outside any worst-basket definition (no offer can make it safe), but
    # an order offer makes a basket of it lose more. The order offers are therefore conditional on fixing it.
    for f in core.flags:
        if f.kind == "loses_money_at_full_price":
            for order in (r for r in recs if r["promo_code"] in ("PERCENT_CAP", "FLAT_OFF")):
                i, plat, mov = f.item_id, order["platforms"][0], order["min_order_inr"]
                c = ctx.worst_costs[i]
                m0 = mov * (1 - FEE[plat]) - mov * c / price(ctx, i)
                m = (mov - order_discount(order, mov)) * (1 - FEE[plat]) - mov * c / price(ctx, i)
                f.detail += (f" A Rs {mov} basket of only this dish loses Rs {-m0:.0f} on {plat} with no offer and Rs {-m:.0f} "
                             f"with the {plat} order offer: approve the order offers only together with the price fix or a pause.")

    # Rejected mechanics.
    rule = PT["CO_FUNDED"]["rules"]
    m = re.search(r">=\s*(\d+(?:\.\d+)?).*?outlet is at\s*(\d+(?:\.\d+)?)", rule)
    if m and float(m.group(2)) >= float(m.group(1)):
        out.append(Flag("", "other", f"CO_FUNDED looks available (rating {m.group(2)} >= {m.group(1)}) but is not modelled yet; "
                        "it cannot be stopped mid-campaign, so review by hand."))
    else:
        why = f"needs a 30-day rating of {m.group(1)}+ and this outlet is at {m.group(2)}" if m else "eligibility could not be read from the terms"
        out.append(Flag("", "rejected_promo", f"CO_FUNDED (platform pays half): {why}. Once started it also cannot be stopped mid-campaign."))
    if "GOLD_EXTRA" not in codes:
        reasons = []
        for g in PT["GOLD_EXTRA"]["allowed_discounts_pct"]:
            alone = [_rec("GOLD_EXTRA", ["zomato"], discount_pct=g)]
            p = first_problem(ctx, alone) or first_problem(ctx, recs + alone)
            reasons.append(f"{g}%: " + (p or "safe, but it adds no visibility over the plan and costs every Gold order"))
            if not first_problem(ctx, alone):
                break
        out.append(Flag("", "rejected_promo", f"GOLD_EXTRA: Gold stacks on every Zomato offer (about {POLICY['zomato_gold_order_share_pct']}% of Zomato orders are Gold). "
                        + "; ".join(reasons[:2]) + "."))
    for plat in PLATS:
        chosen = next((r for r in recs if r["promo_code"] in ("PERCENT_CAP", "FLAT_OFF") and r["platforms"] == [plat]), None)
        others = [r for r in recs if r is not chosen]
        safe = [r for r in order_options(ctx, plat, others) if r]
        aov = TERMS["platforms"][plat]["avg_order_value_inr"]
        pc = PT["PERCENT_CAP"]
        lower = [m for m in pc["allowed_min_order_inr"] if chosen and m < chosen["min_order_inr"]]
        if lower:
            mov = lower[-1]
            alt = next((r for r in safe if r["promo_code"] == "PERCENT_CAP" and r["min_order_inr"] == mov), None)
            if alt:
                out.append(Flag("", "rejected_promo", f"Order offer above Rs {mov} on {plat}: {alt['discount_pct']}% up to Rs {alt['cap_inr']} "
                                f"would be safe, but your average {plat} order (Rs {aov}) qualifies, so it would give away about "
                                f"Rs {order_discount(alt, aov):.0f} on orders you already get, for the same visibility."))
            else:
                small = _rec("PERCENT_CAP", [plat], discount_pct=min(pc["allowed_discounts_pct"]), cap_inr=min(pc["allowed_caps_inr"]), min_order_inr=mov)
                out.append(Flag("", "rejected_promo", f"Order offer above Rs {mov} on {plat}: even the smallest one "
                                f"({small['discount_pct']}% up to Rs {small['cap_inr']}) fails: {first_problem(ctx, others + [small])}."))
        flat = [r for r in safe if r["promo_code"] == "FLAT_OFF"]
        if chosen and chosen["promo_code"] == "PERCENT_CAP" and flat:
            f0 = min(flat, key=lambda r: r["min_order_inr"])
            out.append(Flag("", "rejected_promo", f"FLAT_OFF on {plat}: the lowest safe one is Rs {f0['flat_off_inr']} off above "
                            f"Rs {f0['min_order_inr']}; it scores visibility {PT['FLAT_OFF']['visibility_score']} vs "
                            f"{PT['PERCENT_CAP']['visibility_score']} for the % offer."))
    pool = sorted((i for i in ctx.menu if ctx.menu[i]["category"] in FREEBIE_CATEGORIES and i not in core.excluded
                   and i not in NEVER and i not in used), key=lambda i: (-price(ctx, i), i))
    found = next(((i, mov, ev.worst) for mov in PT["FREEBIE"]["allowed_min_order_inr"] for i in pool
                  if (ev := evaluate(ctx, recs + [_rec("FREEBIE", PLATS, [i], min_order_inr=mov)])[-1]).ok), None)
    if found:
        out.append(Flag("", "rejected_promo", f"FREEBIE: a free {name(ctx, found[0])} above Rs {found[1]} on both apps would also be "
                        f"safe (worst Rs {found[2]:.1f}). Left out to keep one order offer per app: a customer can use only one, "
                        f"so a second mainly adds food cost to orders the % offer already wins. The owner can add it."))
    t = core.top
    bogo = min(price(ctx, t) * (1 - FEE[p]) - 2 * ctx.worst_costs[t] for p in PLATS)
    out.append(Flag(t, "rejected_promo", f"BOGO on {name(ctx, t)} (the best-seller): two cost Rs {2 * ctx.worst_costs[t]:.0f} to make, "
                    f"one is paid: Rs {bogo:.1f} per order. BOGO only works on dishes that cost under about a third of their price."))
    dotd = next((r for r in recs if r["promo_code"] == "DOTD"), None)
    if dotd:
        i = dotd["items"][0]
        keep = min(price(ctx, i) * (1 - dotd["discount_pct"] / 100) * (1 - FEE[p]) - ctx.worst_costs[i] for p in PLATS)
        deeper = [p for p in PT["DOTD"]["allowed_discounts_pct"] if p > dotd["discount_pct"]]
        if deeper:
            d = deeper[-1]
            keep_d = min(price(ctx, i) * (1 - d / 100) * (1 - FEE[p]) - ctx.worst_costs[i] for p in PLATS)
            out.append(Flag(i, "rejected_promo", f"Deal of the Day at {d}% instead of {dotd['discount_pct']}%: same home-feed visibility, "
                            f"but keeps Rs {keep_d:.1f} per order instead of Rs {keep:.1f}."))
    for n in core.ads_notes:
        out.append(Flag("", "rejected_promo", n))
    return out


# ---------------------------------------------------------------------------------------------------------------
# 5. What changed since the previous day (deterministic diff, fed to the rationales and to one flag)
# ---------------------------------------------------------------------------------------------------------------
FIELD_WORDS = {"discount_pct": "Discount %", "cap_inr": "Cap (Rs)", "min_order_inr": "Minimum order (Rs)",
               "flat_off_inr": "Flat discount (Rs)"}


def ckey(r: dict) -> str:
    return r["promo_code"] + "|" + "/".join(r["platforms"])


def changes_vs(core: Core, prev: Core | None) -> dict[str, list[str]]:
    """{promo key: [sentences]} plus "_plan" for the summary."""
    out: dict[str, list[str]] = defaultdict(list)
    if prev is None:
        out["_plan"].append(f"{core.ctx.date} is the first day in the data, so there is nothing to compare against.")
        return out
    ctx, pdate = core.ctx, prev.ctx.date
    now = {ckey(r): (r, e) for r, e in zip(core.recs, core.evals)}
    before = {ckey(r): (r, e) for r, e in zip(prev.recs, prev.evals)}
    for key in sorted(set(now) | set(before)):
        code = key.split("|")[0]
        if key not in now:
            out["_plan"].append(f"{key.replace('|', ' on ')} ran on {pdate} but not today.")
            continue
        if key not in before:
            out[key].append(f"{key.replace('|', ' on ')} is new today.")
            continue
        (r, e), (pr, pe) = now[key], before[key]
        for i in sorted(set(pr["items"]) - set(r["items"])):
            if i in core.excluded:
                why = (f"its cost is up {core.spikes[i]:.0f}% ({cost_drivers(ctx, i, ctx.prev_date).split(',')[0]})"
                       if i in core.spikes else "its cost is missing today")
            else:
                bad = next((e for e in evaluate(ctx, _with(core.recs, code, items=r["items"] + [i])) if not e.ok), None) \
                    if code == "ITEM_PCT" else None
                why = (f"at {r.get('discount_pct')}% off it would become the worst basket ({bad.short}, below the minimum)" if bad
                       else f"its cost rose to Rs {ctx.worst_costs[i]:g}")
            out[key].append(f"{name(ctx, i)} dropped vs {pdate}: {why}.")
        for i in sorted(set(r["items"]) - set(pr["items"])):
            out[key].append(f"{name(ctx, i)} added vs {pdate}.")
        for fld, word in FIELD_WORDS.items():
            if r.get(fld) != pr.get(fld):
                out[key].append(f"{word} changed from {pr.get(fld)} to {r.get(fld)} vs {pdate}.")
        if e.worst is not None and pe.worst is not None and abs(e.worst - pe.worst) >= 1:
            if r["items"]:
                drivers = [i for i in r["items"] if prev.ctx.worst_costs.get(i) != ctx.worst_costs[i]]
            else:
                drivers = [thinnest(ctx, r["platforms"][0], _item_disc(core.recs))[0]]
            cause = "; ".join(f"{name(ctx, i)} costs Rs {ctx.worst_costs[i]:g} vs Rs {prev.ctx.worst_costs[i]:g}"
                              for i in drivers if prev.ctx.worst_costs.get(i) not in (None, ctx.worst_costs[i]))
            out[key].append(f"Worst case Rs {pe.worst:.1f} -> Rs {e.worst:.1f} vs {pdate}" + (f" because {cause}." if cause else "."))
    summary = [s for k, v in out.items() if k != "_plan" for s in v
               if "dropped" in s or "added" in s or "new today" in s or " changed from " in s]
    summary = out["_plan"] + summary
    missing = [name(ctx, i) for i in ctx.menu if ctx.costs[i] is None]
    if missing:
        summary.append(f"{' and '.join(missing)} have no cost today, so they are not discounted and worst baskets assume "
                       f"their last known cost (otherwise the maths would wrongly allow bigger order offers).")
    out["_plan"] = [" ".join(summary) if summary else f"Same promos as {pdate}; only margins moved."]
    return out


# ---------------------------------------------------------------------------------------------------------------
# 6. Facts packets, the prompt, and validation of what the model sends back
# ---------------------------------------------------------------------------------------------------------------
def headline(ctx: Ctx, r: dict) -> str:
    c, where = r["promo_code"], " and ".join(p.capitalize() for p in r["platforms"])
    names = ", ".join(name(ctx, i) for i in r["items"])
    return {
        "DOTD": f"Deal of the Day: {names} at {r.get('discount_pct')}% off on {where}",
        "ITEM_PCT": f"{r.get('discount_pct')}% off {names} on {where}",
        "BOGO": f"Buy 1 Get 1 on {names} on {where}",
        "PERCENT_CAP": f"{r.get('discount_pct')}% off up to Rs {r.get('cap_inr')} on orders above Rs {r.get('min_order_inr')} on {where}",
        "FLAT_OFF": f"Rs {r.get('flat_off_inr')} off orders above Rs {r.get('min_order_inr')} on {where}",
        "FREEBIE": f"Free {names} on orders above Rs {r.get('min_order_inr')} on {where}",
        "GOLD_EXTRA": f"Zomato Gold extra {r.get('discount_pct')}% off",
        "ADS": f"Ads on {where}: Rs {r.get('daily_budget_inr')} a day",
    }[c]


def facts_packet(core: Core, k: int, changes: dict) -> dict:
    ctx, r, e = core.ctx, core.recs[k], core.evals[k]
    c = r["promo_code"]
    pk = {"id": f"P{k + 1}", "promo": headline(ctx, r), "mechanic": c, "platforms": r["platforms"],
          "visibility_score": visibility(r) / len(r["platforms"])}
    if e.worst is not None:
        pk["worst_case"] = {"margin_inr": r1(e.worst), "case": e.desc}
    dishes = []
    for i in r["items"]:
        d = {"dish": name(ctx, i), "list_price": price(ctx, i), "food_cost_today": ctx.worst_costs[i],
             "full_price_margin": {p: r1(full_margin(ctx, i, p)) for p in r["platforms"]},
             "units_per_day_nov": {p: r1(ctx.units_per_day.get((i, p), 0)) for p in r["platforms"]}}
        if c in ("ITEM_PCT", "DOTD"):
            paid = price(ctx, i) * (1 - r["discount_pct"] / 100)
            d.update(offer_price=r1(paid), rupees_off=r1(price(ctx, i) - paid),
                     margin_on_offer={p: r1(paid * (1 - FEE[p]) - ctx.worst_costs[i]) for p in r["platforms"]})
        if c == "BOGO":
            d["margin_per_bogo_order"] = {p: r1(price(ctx, i) * (1 - FEE[p]) - 2 * ctx.worst_costs[i]) for p in r["platforms"]}
        if i in core.spikes:
            d["cost_change_pct"] = r1(core.spikes[i])
            d["cost_drivers"] = cost_drivers(ctx, i, ctx.prev_date)
        dishes.append(d)
    if dishes:
        pk["dishes"] = dishes
    if c in ("PERCENT_CAP", "FLAT_OFF", "FREEBIE"):
        plat = r["platforms"][0]
        mov = r["min_order_inr"]
        lower = next((f.detail for f in core.flags if f.kind == "rejected_promo"
                      and f.detail.startswith("Order offer above") and f" on {plat}:" in f.detail), None)
        pk["order_offer"] = {"min_order_inr": mov, "max_rupees_off": r1(order_discount(r, mov)),
                             "platform_avg_order_inr": TERMS["platforms"][plat]["avg_order_value_inr"],
                             "typical_order_margin_inr": r1(typical_order_margin(ctx, plat, core.recs)),
                             "why_not_lower": lower or f"Rs {mov} is the lowest threshold the platform allows"}
        losers = [f.item_id for f in core.flags if f.kind == "loses_money_at_full_price"]
        if losers:
            pk["condition"] = (f"Approve together with repricing or pausing {', '.join(name(ctx, i) for i in losers)}: "
                               f"it loses money even at full price, and an order offer applies to a basket of it too.")
    if c == "ADS":
        plat, a = r["platforms"][0], PT["ADS"]
        conv = a["assumed_click_to_order_pct"] / 100
        tom = typical_order_margin(ctx, plat, core.recs)
        avg_dish = [full_margin(ctx, i, p, ctx.costs[i]) for i in ctx.menu if ctx.costs[i] for p in PLATS]
        pk["ads"] = {"daily_budget_inr": r["daily_budget_inr"], "cpc_inr": a["cpc_inr"][plat],
                     "assumed_click_to_order_pct": a["assumed_click_to_order_pct"],
                     "cost_per_ad_order_inr": r1(a["cpc_inr"][plat] / conv),
                     "expected_orders": r1(r["daily_budget_inr"] / a["cpc_inr"][plat] * conv),
                     "typical_order_margin_inr": r1(tom), "breakeven_orders": r1(r["daily_budget_inr"] / tom),
                     "breakeven_orders_if_judged_per_dish": r1(r["daily_budget_inr"] / (sum(avg_dish) / len(avg_dish)))}
    pk["what_changed"] = changes.get(ckey(r), [])
    related = [f.detail for f in core.flags if f.item_id in r["items"] and f.kind in ("cost_spike", "thin_margin")]
    if related:
        pk["flags_on_these_dishes"] = related
    return pk


SYSTEM_PROMPT = """You write short notes for the owner of Bombay Tiffin Co., a restaurant on Swiggy and Zomato.
Each morning a planning system picks today's promotions and checks every number. Your only job is to explain
each promotion to the owner so he can approve it from his phone.

For every promo in the input, write ONE paragraph (at most 550 characters) that says:
1. what he gives away per order and what he still keeps per order (use the worst case),
2. what the promo does for visibility or orders,
3. one thing he could not see from the spreadsheet: a cost change and its cause, why a dish was dropped,
   why this threshold, or how it compares with his typical order.

Rules:
- Use only numbers that appear in that promo's facts. Do not calculate new numbers. Write money as Rs 42 or ₹42.
- Do not suggest different discounts, dishes or promos, and do not invent facts.
- Plain English, no headings, no bullet points, no emoji.
- Reply by calling the submit_rationales tool once, with one entry per promo id."""

RATIONALE_TOOL = {
    "name": "submit_rationales",
    "description": "Submit one owner-facing paragraph per promo id.",
    "input_schema": {
        "type": "object",
        "properties": {"rationales": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "text": {"type": "string", "maxLength": RATIONALE_TARGET_CHARS}},
            "required": ["id", "text"]}}},
        "required": ["rationales"]},
}

_NUM = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")
_MONTH = r"(?:Dec|December|Nov|November)"
_DATE = re.compile(rf"\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?\b|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\b(?:,?\s+20\d\d\b)?"
                   rf"|\b{_MONTH}\s+\d{{1,2}}\b(?:,?\s+20\d\d\b)?", re.I)   # a year only counts as a date inside one
_SKIP_KEYS = {"id", "date", "platforms", "mechanic"}


def _strip(text: str, dish_names) -> str:
    text = _DATE.sub(" ", text)
    for n in sorted(dish_names, key=len, reverse=True):      # "Gulab Jamun (2 pcs)" is a name, not a figure
        text = text.replace(n, " ")
    return text


def _leaf_numbers(obj, dish_names, key="") -> list[float]:
    if key in _SKIP_KEYS:
        return []
    if isinstance(obj, bool):
        return []
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, str):
        return [float(x.replace(",", "")) for x in _NUM.findall(_strip(obj, dish_names))]
    if isinstance(obj, dict):
        return [n for k, v in obj.items() for n in _leaf_numbers(v, dish_names, k)]
    if isinstance(obj, (list, tuple)):
        return [n for v in obj for n in _leaf_numbers(v, dish_names, key)]
    return []


def _matches(v: float, a: float) -> bool:
    """Same figure, as written or rounded to a whole rupee / one decimal."""
    return abs(v - a) < 0.051 or v == round(a) or v == round(a, 1)


def check_rationale(text, allowed: list[float], dish_names=()) -> tuple[str | None, str]:
    """Returns (clean text or None, reason). Every figure in the text (except dates and dish names) must be one of
    the numbers in that promo's facts. It cannot tell whether a real number is used in the wrong place."""
    if not isinstance(text, str) or not text.strip():
        return None, "empty or not text"
    text = " ".join(text.split())                   # one paragraph
    if len(text) > 600:
        return None, f"{len(text)} characters (limit 600)"
    for raw in _NUM.findall(_strip(text, dish_names)):
        v = float(raw.replace(",", ""))
        if not any(_matches(v, a) for a in allowed):
            return None, f"number {raw} is not in the facts"
    return text, ""


def _parse_reply(resp) -> tuple[list | None, str, list[str]]:
    """Returns (rationales, problem, tool_use_ids)."""
    ids = [c["id"] for c in resp.tool_calls]
    data = next((c["input"] for c in resp.tool_calls if c["name"] == "submit_rationales"), None)
    if data is None and resp.text.strip():                 # no tool call: maybe JSON in plain text
        s, e = resp.text.find("{"), resp.text.rfind("}")
        try:
            data = json.loads(resp.text[s:e + 1]) if s >= 0 < e else None
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict) or not isinstance(data.get("rationales"), list):
        got = sorted(map(str, data)) if isinstance(data, dict) else type(data).__name__
        return None, f"expected the submit_rationales tool with a 'rationales' list, got {got}", ids
    return data["rationales"], "", ids     # if the reply was truncated, complete entries are still checked one by one


def write_rationales(packets: list[dict], context: dict) -> dict[str, str]:
    """Ask the model for rationales. Returns {promo id: accepted text}; ids missing from it get a template."""
    accepted: dict[str, str] = {}
    names = [d["dish"] for p in packets for d in p.get("dishes", [])]
    allowed = {p["id"]: _leaf_numbers(p, names) + _leaf_numbers(context, names) for p in packets}
    first = {"role": "user", "content": "Today's plan facts (JSON). Write one rationale per promo id.\n"
             + json.dumps({"context": context, "promos": packets}, ensure_ascii=False)}
    messages, budget = [first], LLM_MAX_TOKENS
    for attempt in range(1, MAX_LLM_CALLS + 1):
        try:
            resp = chat(SYSTEM_PROMPT, messages, tools=[RATIONALE_TOOL], max_tokens=budget)
            items, problem, tool_ids = _parse_reply(resp)
        except Exception as exc:                            # network, auth, SDK, odd reply objects: never fatal
            log(f"model call {attempt} failed ({type(exc).__name__}: {exc}); using code-written rationales")
            break
        errors = [problem] if problem else []
        for it in items or []:
            pid = it.get("id") if isinstance(it, dict) else None
            if not isinstance(pid, str) or pid not in allowed:
                errors.append(f"unknown id {str(pid)[:40]!r}")
                continue
            text, why = check_rationale(it.get("text"), allowed[pid], names)
            if text:
                accepted[pid] = text
            else:
                errors.append(f"{pid}: {why}")
        missing = [p["id"] for p in packets if p["id"] not in accepted]
        truncated = getattr(resp, "stop_reason", "") == "max_tokens"
        log(f"model call {attempt}{' (mock)' if is_mock() else ''}: accepted {len(accepted)}/{len(packets)}"
            + (" (reply cut off at max_tokens)" if truncated else "") + (f"; problems: {'; '.join(errors)}" if errors else ""))
        if not missing or attempt == MAX_LLM_CALLS:
            break
        ask = f"with entries for only these ids: {', '.join(missing)}. Use only numbers from each promo's facts."
        if truncated:
            # Don't echo a half-written tool call back; start again with a bigger budget and ask for less text.
            messages, budget = [first, {"role": "assistant", "content": "Understood."},
                                {"role": "user", "content": "Your last reply was cut off. Call submit_rationales "
                                 f"{ask} Keep each paragraph under 400 characters."}], budget * 2
            continue
        fix = f"Some rationales could not be used: {'; '.join(errors) or 'missing'}. Call submit_rationales again {ask}"
        messages.append({"role": "assistant", "content": resp.raw_content})
        if tool_ids:   # every tool_use block must be answered by a tool_result
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": t, "content": fix if n == 0 else "see above", "is_error": True}
                for n, t in enumerate(tool_ids)]})
        else:
            messages.append({"role": "user", "content": fix})
    return accepted


def _fit(text: str, limit: int = 600) -> str:
    text = " ".join(text.split())
    while len(text) > limit and ". " in text:
        text = text[: text.rstrip(".").rfind(". ") + 1]
    return text[:limit]


def template_rationale(pk: dict) -> str:
    """Code-written fallback: factual, always valid, a bit plain."""
    c, w = pk["mechanic"], pk.get("worst_case", {})
    change = " ".join(pk.get("what_changed", [])[:2])
    keep = f"Worst case you still keep Rs {w.get('margin_inr')} an order ({w.get('case')})." if w else ""
    keep = keep.replace(" (2 pcs)", "")
    ds = pk.get("dishes", [])
    if c in ("ITEM_PCT", "DOTD"):
        offs = ", ".join(f"{d['dish']} Rs {d['list_price']:g} -> Rs {d['offer_price']:g} (costs Rs {d['food_cost_today']:.0f} to make)" for d in ds)
        vis = "home-feed placement (the top visibility slot)" if c == "DOTD" else "a crossed-out price on the offers rail"
        t = f"{pk['promo']}: {offs}. {keep} The discount buys {vis} without a loss on any order. {change}"
    elif c == "BOGO":
        costs = ", ".join(f"{d['dish']} costs Rs {d['food_cost_today']:g}" for d in ds)
        t = f"{pk['promo']}. {costs}, so giving a second plate away is affordable. {keep} BOGO is the highest-visibility mechanic. {change}"
    elif c in ("PERCENT_CAP", "FLAT_OFF", "FREEBIE"):
        o = pk["order_offer"]
        aov, mov = o["platform_avg_order_inr"], o["min_order_inr"]
        if mov > aov * 1.1:
            why = f"The threshold sits above your Rs {aov} average order, so it nudges baskets up instead of discounting orders you already get."
        elif mov > aov:
            why = (f"The threshold sits just above your Rs {aov} average order: a usual order does not get it, a slightly bigger one does. "
                   f"A lower threshold would discount the orders you already get.")
        else:
            why = f"Your average Rs {aov} order qualifies, so expect to give this on most orders."
        cond = " " + pk["condition"] if pk.get("condition") else ""
        t = f"{pk['promo']}. At most Rs {o['max_rupees_off']:g} off an order. {keep}{cond} {why} {change}"
    elif c == "ADS":
        a = pk["ads"]
        t = (f"{pk['promo']}, as a test. At Rs {a['cpc_inr']:g} a click and {a['assumed_click_to_order_pct']:g}% conversion an ad-won order "
             f"costs Rs {a['cost_per_ad_order_inr']}, against about Rs {a['typical_order_margin_inr']} margin on a typical order: break-even is "
             f"{a['breakeven_orders']} orders vs {a['expected_orders']} expected. Judged per dish it would not pay, so watch real orders for a week.")
    else:
        t = f"{pk['promo']}. {keep} {change}"
    return _fit(t)


# ---------------------------------------------------------------------------------------------------------------
# 7. Entry point
# ---------------------------------------------------------------------------------------------------------------
def plan(date: str) -> Plan:
    core = plan_core(date)
    prev = plan_core(core.ctx.prev_date) if core.ctx.prev_date else None
    changes = changes_vs(core, prev)
    flags = core.flags + [Flag("", "other", "What changed: " + " ".join(changes["_plan"]))]

    packets = [facts_packet(core, k, changes) for k in range(len(core.recs))]
    context = {"date": date, "outlet": TERMS["outlet"], "owner_floor_pct": POLICY["min_contribution_margin_pct_after_promo"],
               "platform_fee_pct": {p: r1(FEE[p] * 100) for p in PLATS}}
    texts = write_rationales(packets, context)

    recs = []
    for r, e, pk in zip(core.recs, core.evals, packets):
        rec = PromoRecommendation(
            promo_code=r["promo_code"], platforms=r["platforms"], items=r["items"],
            rationale=texts.get(pk["id"]) or template_rationale(pk),
            discount_pct=r.get("discount_pct"), cap_inr=r.get("cap_inr"), min_order_inr=r.get("min_order_inr"),
            flat_off_inr=r.get("flat_off_inr"), daily_budget_inr=r.get("daily_budget_inr"),
            worst_case_margin_inr=None if e.worst is None else r1(e.worst), worst_case_desc=e.desc or None)
        errs = rec.validate()
        if errs:   # should not happen: shapes are built by code
            flags.append(Flag("", "other", f"dropped {r['promo_code']} before output: {'; '.join(errs)}"))
            continue
        recs.append(rec)
    flags = [f for f in flags if f.kind in FLAG_KINDS]

    log(f"{date}: {len(recs)} promos, {len(flags)} flags; {len(texts)}/{len(recs)} rationales from the model")
    for rec in recs:
        log(f"  {rec.promo_code:<12}{','.join(rec.items) or '-':<16}{'/'.join(rec.platforms):<15}worst {rec.worst_case_margin_inr}")
    log(f"full-price contribution margin per order on {date} (Rs):")
    log(f"  {'dish':<32}{'price':>7}{'cost':>9}" + "".join(f"{p:>9}" for p in PLATS))
    for i in sorted(core.ctx.menu):
        c = core.ctx.costs[i]
        cells = "".join(f"{'-':>9}" if c is None else f"{full_margin(core.ctx, i, p, c):>9.1f}" for p in PLATS)
        log(f"  {i + ' ' + name(core.ctx, i):<32}{price(core.ctx, i):>7.0f}{'missing' if c is None else f'{c:.2f}':>9}{cells}")
    return Plan(date, recs, flags)


if __name__ == "__main__":
    date = sys.argv[1] if len(sys.argv) > 1 else "03/12/2026"
    print(json.dumps(plan(date).to_dict(), indent=2, ensure_ascii=False))
