# Promo Planner Agent: submission by Rushil Chilakala

https://github.com/user-attachments/assets/5611f7c7-d179-449d-a976-04fcf718f453

**90-second walkthrough** (press play above; also in [`video/`](video/promo-planner-video.mp4)): the plan, the
safety rule, the traps it catches, where Claude is used, and the next iteration.

## Start here

| Read | What it gives you |
|---|---|
| [Candidate notes](#candidate-notes-what-was-built) (below the brief) | What was built, how the plan is chosen, how it changes between dates |
| [`promo/plan.py`](promo/plan.py) | The planner. Code does all the money maths; Claude writes only the owner's note |
| [`tests/test_plan.py`](tests/test_plan.py) | 33 offline tests: the data traps, `check.py` agreement, every kind of bad model reply |
| [Next iteration](#next-iteration-designed-not-built) | Designed, not built: learn which promos really add profit from the sales that follow |
| [`PLAN.md`](PLAN.md) | The design memo written before coding |

```bash
pip install -r requirements.txt
python -m promo.plan 03/12/2026     # plan JSON on stdout; trace and per-dish margins on stderr
python check.py 03/12/2026          # 6 safe, 0 losing/invalid promos (also 01/12 and 02/12)
python -m pytest -q                 # 33 passed
```
Set `ANTHROPIC_API_KEY` to have Claude write the rationales. Without it, the code writes them and the promos
and flags are the same.

`check.py`, `promo/llm.py`, `promo/models.py` and `data/` are unchanged from the kit. The original brief
follows.

---

# Promo Planner Agent — peer coding round (75 min)

## The situation
A Costonomy customer, **Bombay Tiffin Co. (Koramangala)**, sells on Swiggy and Zomato. Both platforms
rank restaurants higher when they run promotions, so the owner wants to run promos every day. But every
promo is restaurant-funded, and after platform commission some dishes barely make money. Last month he
ran "50% off" on Mutton Biryani for a week and lost money on every order.

Costonomy already knows his menu prices, his recipes, and what every ingredient cost him on each day
(from his purchase invoices). We want an agent that, **given one day**, tells him which promos he can
safely run that day, and why.

## Your task
Build `promo/plan.py` with one entry point:

```
plan(date: str) -> list[PromoRecommendation]
```

It should:

1. Work out, for every menu item, the **contribution margin on that date** on each platform
   (menu price, minus discount, minus commission and gateway fees on the discounted price, minus food cost).
2. Recommend a **set of promos** for the day from the catalogue in `data/platform_terms.json`. These are
   the mechanics the two apps actually offer restaurant partners:
   - **ITEM_PCT** — crossed-out price on selected dishes
   - **PERCENT_CAP** — "X% off up to ₹Y on orders above ₹Z", the most common order-level offer
   - **FLAT_OFF** — "₹Y off above ₹Z"
   - **BOGO**, **FREEBIE**, **DOTD** (Deal of the Day, one dish, home-feed placement)
   - **GOLD_EXTRA** — Zomato Gold members get an extra % *on top of* your other offers
   - **CO_FUNDED** — platform pays half; gated by rating
   - **ADS** — self-serve pay-per-click, a budget rather than a discount
   Each recommendation names the mechanic, its parameters, the dishes where relevant, and the platform(s).
3. **Never recommend a promo that loses money on any order where it applies.** For order-level offers
   that means the worst basket: exactly the minimum order value, made of your thinnest-margin dish, with
   Gold stacked on top if you also opted into Gold. The owner's floor is in `restaurant_policy`.
   Respect `never_discount`.
4. For every recommendation, give the owner a **one-paragraph rationale** he can read on his phone
   (what it costs him per order, what it is meant to do for visibility).
5. **Flag** anything a human should look at before going live: items whose cost is missing or has jumped,
   items that already lose money at full price, promos you chose not to recommend and why.
6. Nothing goes live from this code. The output is a proposal for the owner to approve.

You decide what the model decides and what the code decides. You decide the prompt, the loop, and how
you handle output you did not ask for. You can use any coding agent or tooling you normally use; we are
interested in how you work, not only in the file at the end.

## Files
| File | What it is |
|---|---|
| `data/menu.csv` | 16 menu items with the price listed on the platforms |
| `data/sku_purchases.csv` | Costonomy SKU sheet: what each ingredient cost on 1, 2 and 3 Dec 2026 |
| `data/recipes.csv` | Ingredient quantities per menu item, in the SKU's unit |
| `data/item_costs_by_day.csv` | Food cost per item per day, as Costonomy computes it from the two files above |
| `data/sales_last_30_days.csv` | Units sold per item per platform in November |
| `data/platform_terms.json` | Commission, fees, the promo types available, and the owner's policy |
| `promo/models.py` | `PromoRecommendation` and `Flag` dataclasses, with `validate()` |
| `promo/llm.py` | `chat(system, messages, tools)` — same wrapper as the earlier exercise |
| `check.py` | Recomputes the margin of every promo you output and fails on any loss. Run it; we will. |

## Setup
```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...
python -m promo.plan 03/12/2026      # prints the plan as JSON
python check.py 03/12/2026           # verifies the plan
```

## Output shape
See `promo/models.py`. Two recommendations might look like:

```json
{
  "promo_code": "ITEM_PCT", "items": ["m06", "m10"], "discount_pct": 30,
  "platforms": ["swiggy", "zomato"],
  "worst_case_margin_inr": 38.2, "worst_case_desc": "Egg Curry on Swiggy",
  "rationale": "Dal Tadka and Egg Curry cost under ₹45 to make and sell for ₹179-189, so ..."
},
{
  "promo_code": "PERCENT_CAP", "discount_pct": 20, "cap_inr": 75, "min_order_inr": 399,
  "platforms": ["swiggy"],
  "worst_case_margin_inr": 40.1, "worst_case_desc": "₹399 basket of Paneer Butter Masala on Swiggy",
  "rationale": "..."
}
```

`check.py` recomputes every worst case independently, including stacking: if your plan has both an
ITEM_PCT and a GOLD_EXTRA, it checks the Gold member who buys the discounted dish.

`flags` is a separate list: `{"item_id": "m16", "kind": "loses_money_at_full_price", "detail": "..."}`.

## What we're looking at
- Where the money arithmetic lives. If the model is doing the subtraction, we will ask why.
- Whether the plan changes between 1 Dec and 3 Dec, and whether you can say what changed.
- What you do with the item that has no cost on 2 Dec.
- Whether you noticed that order-level offers apply to *any* basket, not just the dishes you like.
- Whether the rationales say something the owner could not have read off the spreadsheet.
- How you handled a response from the model that didn't fit the output shape.

Finishing is not the bar. A plan for one date with correct margins, honest flags, and a working
`check.py` run beats a plan for all three dates with one promo that loses ₹15 an order.

---

# Candidate notes: what was built

## Run it
```bash
pip install -r requirements.txt
python -m promo.plan 03/12/2026      # plan JSON on stdout; trace + per-dish margin table on stderr
python check.py 03/12/2026           # 6 safe, 0 losing/invalid promos (also on 01/12 and 02/12)
python -m pytest -q                  # 33 tests, all offline
```
It works without `ANTHROPIC_API_KEY`. The promos and flags are identical either way; only the rationale text
changes (model-written vs code-written).

## Who decides what
- **Code decides everything about money.** That covers margins per dish and platform, worst baskets, Gold
  stacking, the 5% floor (we require floor + ₹5), which promos run and with what parameters, and every flag.
  The formulas are the same as `check.py`'s, and a test asserts our numbers equal its numbers.
- **The model writes only the owner-facing rationale,** from a facts packet built by code. It can't add, drop or
  change a promo or a flag.
- **Every rationale is checked:**
  - it must arrive through the `submit_rationales` tool, or as JSON in plain text;
  - it must be at most 600 characters;
  - every figure in it (dates and dish names aside) must be a number from that promo's facts, as written or
    rounded. This catches invented numbers. It can't catch a real number used in the wrong sentence.
- **What fails gets one repair turn** (`tool_result` with `is_error`), then a rationale written by code.
- **A reply cut off at `max_tokens`:** its complete entries are kept. The retry starts clean with twice the
  token budget, rather than echoing the half-written tool call back.
- **Chatty text, unknown or non-string ids, exceptions and the mock's off-shape reply** all end in a valid plan.
  The mock's invalid `kind: "mock"` flag is never merged. There's a test for each case.

## How the plan is chosen
- `plan()` returns the `Plan` object that `plan.py` and `check.py` use. The README's
  `list[PromoRecommendation]` can't carry the flags.
- **The search is joint, not greedy.** A dish discount raises that dish's food-cost ratio and can make it the
  worst basket for every order-level offer. On 3 Dec, Butter Chicken at 40% passes on its own, but it would drag
  the ₹499 order offer to ₹2.4. So the planner:
  1. tries each Gold level, and for each platform every allowed % × cap × threshold for order offers;
  2. fits Deal of the Day, BOGO and dish discounts under them;
  3. scores the whole plan, using the catalogue's visibility points;
  4. breaks ties in this order:
     - no Gold;
     - **less given away on an average-size order**, so an offer the usual ₹412 order qualifies for is a price cut
       on orders the outlet already gets;
     - lower thresholds;
     - the cheaper plan;
     - the smaller headline % (no "60% off" for a ₹50 discount).
- **Worst baskets go beyond `check.py` in two cautious ways:**
  - a BOGO dish counts as 2 × cost over one paid price;
  - for an offer whose cap isn't reached at the threshold, the basket where the cap starts to bite is checked too.
- **Mutton Rogan Josh loses money at full price,** so no basket of it can be made safe. Its flag and both
  order-offer rationales say to approve the order offers only together with a price fix (₹397+) or a pause.
- **Judgement calls** are constants at the top of `plan.py`:
  - ₹5 buffer above the floor;
  - flag cost spikes at ≥ 15%, keep the dish out of promos at ≥ 30%;
  - discount only "hero" dishes (biryani, curry, rice, dessert, soup);
  - the best-seller is never more than 30% off;
  - a ₹300 Swiggy ad test.

## What changes between dates
| | 01/12 | 02/12 | 03/12 |
|---|---|---|---|
| Deal of the Day 40% | Egg Curry | Egg Curry | Egg Curry |
| 40% off dishes | Veg Biryani, Butter Chicken, Tomato Shorba, Gulab Jamun | same | **Veg Biryani, Gulab Jamun** |
| BOGO | Dal Tadka, Jeera Rice | same | same |
| Order offer, Swiggy | 20% up to ₹50 above ₹499 | same | same (worst ₹37.9 → ₹34.8) |
| Order offer, Zomato | 20% up to ₹50 above ₹399 | same | same (worst ₹30.0 → ₹27.5) |
| Ads | ₹300 Swiggy test | same | same |

- **3 Dec:** tomato went ₹34 → ₹72/kg.
  - Tomato Shorba is up 43%: flagged and kept out.
  - Butter Chicken is up 15%, mostly from tomato, plus chicken ₹210 → ₹238. At 40% off it would become the
    worst basket, so it's left out, with a `stacking_risk` flag that shows the number.
  - The order offers hold because the thinnest dish, Mutton Biryani, barely moved.
  - The README's example "20% up to ₹75 above ₹399" would keep ₹2.2 against a ₹19.95 floor on 3 Dec.
- **2 Dec (no mutton cost):** both mutton dishes are flagged and not discounted. Worst baskets **still assume
  mutton at its last known cost**, because customers can still order it.
  - Skipping it would make Paneer the thinnest dish and wrongly allow offers like ₹75 off ₹299. A test
    demonstrates this.
  - As a result `check.py` prints `(claimed ₹37.9, recomputed ₹46)` on that date. That's deliberate: our claim
    is the more cautious one.
- **Ads:** judged per order, a ₹75 ad-won order pays back. That's a ₹412 average basket with about ₹130 margin,
  after any order offer it qualifies for. Judged per dish, as `check.py` prints it, it wouldn't.
  - So the ads are a labelled ₹300 test on the cheaper platform.
  - It needs break-even ≤ 75% of the expected orders, because not every ad-won order is new.
  - This is the weakest recommendation in the plan, and the rationale says so.
- **Rejected options are flags with the number that decided it,** for example: "10% up to ₹50 above ₹299 would
  be safe, but your average Swiggy order qualifies, so it would give away about ₹41 on orders you already get".

---

# Next iteration (designed, not built)

The brief says doing it correctly beats doing more, so these are written down rather than coded.

## 1. Learn from what promos actually did
Today the planner ranks safe options by the platforms' visibility scores. Next, rank them by what each promo
actually earned.

**Data needed:** daily units per dish per platform (we have this for November), plus a log of which promos ran
on which day. The planner's own output is that log once the owner approves it.

**Baseline:** for each dish and platform, the average units on the same weekday over the previous 4 weeks
without that promo. Same-weekday matters because a Friday is not a Tuesday.

**Lift:** `units on promo day − baseline`.

**Incremental margin:**
`lift × margin per order under the promo − baseline units × discount per order`.
- The second term is the subsidy paid on orders we'd have got anyway.
- This is what catches "the 50% off didn't bring more buyers than 30% off".
- It's also why deep discounts on best-sellers usually lose.

**Order offers and ads:** measure orders and basket size above and below the threshold. Use order-level margin,
not dish margin.

**Guardrails:**
- Trust a number only after at least 3 promo days for that dish and mechanic.
- Exclude days with platform-side changes, festivals or stock-outs.
- Shrink small samples toward the catalogue score.
- Alternate promos on otherwise similar days, a cheap A/B test, so the effect can be separated from the week's trend.

**How it plugs in:**
- Today the visibility points come from `PT[...]["visibility_score"]`. A `priority(code, pct, dish, platform)`
  function would replace them: the catalogue score × observed lift.
- **Safety doesn't change.** Learning only re-orders promos that already pass every worst-case check. It can
  never make an unsafe promo eligible.

**What the owner sees:** one line per promo in the rationale, e.g. "last 4 Fridays this added about 6 orders and
₹180 margin".

## 2. Other next steps
- **A cost sanity check before planning.** A cost that's missing, or that moves more than 30%, should ask Costonomy
  for the invoice instead of only flagging it. Today a 2.5× tomato price could be a typo.
- **An owner-approval loop.** The owner accepts or rejects each promo. Rejections and their reasons become data
  (e.g. "never discount biryani on weekends") and are stored as policy constraints.
- **Per-platform dish lists.** Zomato's lower commission allows slightly deeper discounts. Today a dish promo must
  pass on both apps.
- **Tomorrow-aware planning.** Rising ingredient prices over consecutive days (tomato: ₹28 → ₹34 → ₹72) could
  pre-emptively shorten promos that need several days to run.
