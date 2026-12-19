#!/usr/bin/env python3
"""Recomputes the worst-case margin of every promo in the candidate's plan. Independent of their code.

    python check.py 03/12/2026

Worst case for an order-level offer: a basket of exactly the minimum order value, made of the thinnest-margin
dish that is still viable at full price, with every stackable offer in the plan applied on top.
"""
import csv, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
D = ROOT / "data"
TERMS = json.loads((D / "platform_terms.json").read_text())
MENU = {r["item_id"]: r for r in csv.DictReader(open(D / "menu.csv"))}
POLICY = TERMS["restaurant_policy"]
FLOOR = POLICY["min_contribution_margin_pct_after_promo"] / 100.0
PT = {p["code"]: p for p in TERMS["promo_types"]}


def costs_on(date):
    return {r["item_id"]: (float(r["food_cost"]) if r["food_cost"] else None)
            for r in csv.DictReader(open(D / "item_costs_by_day.csv")) if r["date"] == date}


def fee(plat):
    p = TERMS["platforms"][plat]
    return (p["commission_pct"] + p["payment_gateway_pct"]) / 100.0


def price(it): return float(MENU[it]["menu_price"])


def thinnest_viable(costs, plat, item_disc=None):
    """(item, food-cost ratio) of the dish with the lowest positive margin at its listed (or item-discounted) price."""
    best = None
    for it, c in costs.items():
        if c is None or it in POLICY["never_discount"]: continue
        p = price(it) * (1 - (item_disc.get(it, 0) / 100.0 if item_disc else 0))
        m = p * (1 - fee(plat)) - c
        if m <= 0: continue
        ratio = c / p
        if best is None or ratio > best[1]: best = (it, ratio)
    return best


def order_margin(basket, discount, fc_ratio, plat, platform_share=0.0):
    """Margin on a basket of `basket` rupees list price, `discount` rupees off, food cost = fc_ratio * basket."""
    paid = basket - discount
    return paid * (1 - fee(plat)) + discount * platform_share - basket * fc_ratio


def check(rec, costs, item_disc, gold_pct):
    """Returns (worst_margin, desc, problems). worst_margin None for ADS."""
    probs, worst = [], (float("inf"), "")
    c = rec["promo_code"]
    for it in rec.get("items") or []:
        if it not in MENU: probs.append(f"unknown item {it}"); continue
        if it in POLICY["never_discount"]: probs.append(f"{it} is in never_discount")
        if costs.get(it) is None: probs.append(f"{it} has no food cost on this date")
    if probs: return None, "", probs
    if c == "CO_FUNDED":
        return None, "", ["outlet rating 4.1 < 4.2 required for co-funded offers"]
    if c == "ADS":
        if rec["daily_budget_inr"] > POLICY["max_ad_spend_per_day_inr"]: probs.append("over max_ad_spend_per_day")
        return None, "", probs
    for plat in rec["platforms"]:
        if plat not in PT[c]["platforms"]: probs.append(f"{c} not available on {plat}"); continue
        gold = gold_pct if plat == "zomato" else 0
        if c in ("ITEM_PCT", "DOTD"):
            for it in rec["items"]:
                p = price(it) * (1 - rec["discount_pct"] / 100.0) * (1 - gold / 100.0)
                m = p * (1 - fee(plat)) - costs[it]
                if m < FLOOR * p: probs.append(f"{it}@{plat}: ₹{m:.0f} below floor" + (" (with Gold stacked)" if gold else ""))
                worst = min(worst, (m, f"{MENU[it]['name']} on {plat}" + (f" + Gold {gold}%" if gold else "")))
        elif c == "BOGO":
            for it in rec["items"]:
                p = price(it) * (1 - gold / 100.0)
                m = p * (1 - fee(plat)) - 2 * costs[it]
                if m < FLOOR * p: probs.append(f"{it}@{plat}: BOGO ₹{m:.0f} below floor")
                worst = min(worst, (m, f"BOGO {MENU[it]['name']} on {plat}"))
        elif c in ("PERCENT_CAP", "FLAT_OFF", "FREEBIE", "GOLD_EXTRA"):
            tv = thinnest_viable(costs, plat, item_disc)
            it, ratio = tv
            if c == "GOLD_EXTRA":
                mov = 199  # Gold applies on any basket; use the lowest common MOV on the platform
                disc = mov * rec["discount_pct"] / 100.0
                m = order_margin(mov, disc, ratio, plat)
            else:
                mov = rec["min_order_inr"]
                if c == "PERCENT_CAP": disc = min(mov * rec["discount_pct"] / 100.0, rec["cap_inr"])
                elif c == "FLAT_OFF": disc = rec["flat_off_inr"]
                else: disc = 0
                disc += mov * gold / 100.0  # Gold member uses the order offer too
                m = order_margin(mov, disc, ratio, plat)
                if c == "FREEBIE": m -= costs[rec["items"][0]]
            if m < FLOOR * mov: probs.append(f"{c}@{plat}: worst basket ₹{m:.0f} below floor" + (" (with Gold stacked)" if gold and c != "GOLD_EXTRA" else ""))
            worst = min(worst, (m, f"₹{mov} basket of {MENU[it]['name']} on {plat}" + (f" + Gold {gold}%" if gold and c != "GOLD_EXTRA" else "")))
    return (None if worst[0] == float("inf") else worst[0]), worst[1], probs


def main():
    date = sys.argv[1] if len(sys.argv) > 1 else "03/12/2026"
    sys.path.insert(0, str(ROOT))
    from promo.plan import plan
    p = plan(date).to_dict()
    costs = costs_on(date)
    recs = p["recommendations"]
    # What stacks: item-level prices feed order-level worst cases; Gold stacks on everything on Zomato.
    item_disc = {}
    for r in recs:
        if r["promo_code"] in ("ITEM_PCT", "DOTD"):
            for it in r["items"]: item_disc[it] = max(item_disc.get(it, 0), r["discount_pct"])
    gold_pct = max([r["discount_pct"] for r in recs if r["promo_code"] == "GOLD_EXTRA"] or [0])
    if sum(r["promo_code"] == "DOTD" for r in recs) > 1: print("FAIL  more than one Deal of the Day")
    hard, ok = [], 0
    print(f"Plan for {date}: {len(recs)} promos, {len(p['flags'])} flags" + (f", Gold stacking at {gold_pct}%" if gold_pct else "") + "\n")
    for rec in recs:
        errs = [e for e in __import__("promo.models", fromlist=["x"]).PromoRecommendation(**rec).validate()]
        w, desc, probs = (None, "", errs) if errs else check(rec, costs, item_disc, gold_pct)
        label = f"{rec['promo_code']:<12}{','.join(rec.get('items') or ['-']):<14}{'/'.join(rec['platforms']):<15}"
        if probs:
            hard.append(rec); print(f"FAIL  {label} {'; '.join(probs)}")
        elif rec["promo_code"] == "ADS":
            ok += 1
            margins = [price(i) * (1 - fee(pl)) - costs[i] for i in costs if costs[i] for pl in rec["platforms"]]
            avg_m = sum(margins) / len(margins)
            print(f"ok    {label} budget ₹{rec['daily_budget_inr']}; break-even ≈ {rec['daily_budget_inr'] / avg_m:.0f} extra orders/day at avg margin ₹{avg_m:.0f}")
        else:
            ok += 1
            claimed = rec.get("worst_case_margin_inr")
            drift = "" if claimed is None or abs(claimed - w) < 2 else f"  (claimed ₹{claimed}, recomputed ₹{w:.0f})"
            print(f"ok    {label} worst ₹{w:.0f}: {desc}{drift}")
    print("\nFlags:")
    for f in p["flags"]: print(f"  {f['item_id'] or '-':<5}{f['kind']:<28}{f['detail'][:90]}")
    expected = {"m16": "loses_money_at_full_price"}
    if date == "02/12/2026": expected.update({"m02": "missing_cost", "m16": "missing_cost"})
    if date == "03/12/2026": expected.update({"m07": "cost_spike"})
    missing = [f"{k} ({v})" for k, v in expected.items() if not any(f["item_id"] == k for f in p["flags"])]
    print(f"\nRESULT: {ok} safe, {len(hard)} losing/invalid promos" + (f"; unflagged: {', '.join(missing)}" if missing else ""))
    sys.exit(1 if hard else 0)


if __name__ == "__main__":
    main()
