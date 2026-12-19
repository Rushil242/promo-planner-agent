# Promo Planner — design memo (written before the build)

> This is the plan as reviewed before coding, kept to show the process. **What was actually built, and the final
> numbers, are in README.md → "Candidate notes".** Changes made during the build are marked *(build)*.

Status: design only. A throwaway prototype of the money part (no LLM) was run against the real `check.py`.
Result on all three dates: **0 losing or invalid promos**. Every number below comes from that run, not from estimates.

---

## 0. The short version

- **Code decides everything that touches money or safety.** That covers margins, worst baskets, Gold stacking,
  floor checks, which promos run and with what parameters, and all flags.
- **The model only writes the owner-facing rationales.** It writes them from a facts packet the code builds. It
  cannot add, remove or change a promo, and cannot add a flag. If its output is off-shape, we retry once, then
  fall back to a template sentence written by code. The plan is always valid, even with no API key.
- **The search is joint, not greedy.** A dish discount changes the worst basket for every order-level offer.
  The planner therefore picks the order-level offer first, then fits dish discounts under it (see §4.3).
- **Unknown cost is treated as the last known cost, never as zero.** On 2 Dec mutton is excluded from promos,
  and the worst basket still assumes mutton at its 1 Dec cost (see §5.2).

---

## 1. Who decides what

| Decision | Code | Model | Why |
|---|---|---|---|
| Margin per dish, per platform, per date | ✅ | | Arithmetic must be exact and testable. |
| Worst basket for order-level offers, with Gold stacked | ✅ | | Same reason; `check.py` recomputes it. |
| Which promos, which dishes, what % / cap / threshold | ✅ | | It's a small search with a clear objective, so code can do it exactly and reproducibly. |
| Flags (missing cost, spikes, losses, rejections) | ✅ | | They're facts. They must not depend on the model's mood. |
| What changed since the previous day | ✅ | | It's a diff of two plans and two cost tables. |
| Rationale paragraph for the owner | | ✅ | This is the only part where language adds value: turning numbers into "why this matters to you". |

In one line: the model never does subtraction. It gets numbers we already verified and turns them into a sentence the owner can act on.

---

## 2. Economics engine (mirrors `check.py` exactly)

`fee(platform)`: Swiggy 25% + 2% = **27%**; Zomato 23% + 2% = **25%**. Fees are charged on the post-discount price.
Floor: margin ≥ **5% of the price paid** (item-level) or **5% of the minimum order value** (order-level).

| Mechanic | Margin formula (per order) |
|---|---|
| Full price | `p·(1−fee) − cost` |
| ITEM_PCT / DOTD | `paid = p·(1−d)·(1−gold)` → `paid·(1−fee) − cost` |
| BOGO | `p·(1−gold)·(1−fee) − 2·cost` (commission on the paid unit only) |
| PERCENT_CAP | `disc = min(mov·pct, cap) + mov·gold` → `(mov−disc)·(1−fee) − mov·r*` |
| FLAT_OFF | `disc = flat + mov·gold`, same formula |
| FREEBIE | order margin with `disc = mov·gold`, minus the free dish's food cost (no commission on it) |
| GOLD_EXTRA | `mov = 199`, `disc = 199·gold` |

`r*` = food-cost ratio of the **thinnest viable dish**: the highest `cost / price` among dishes that make money
at their listed price. The price used is **after our own item discounts**. Coke (`never_discount`) and
loss-makers are excluded, which matches the checker.

**Plan-level evaluation.** Every promo is evaluated together with the rest of the plan: item discounts feed
`r*`, and Gold stacks on every Zomato promo. This is exactly what `check.py` does, so our claimed
`worst_case_margin_inr` matches its number within ₹2 (with one deliberate exception on 2 Dec, §5.2).

**Safety buffer.** We require **floor + ₹5**, not just the floor. A promo ₹0.50 above the floor is one tomato
invoice away from a loss. Example: "20% up to ₹50 on ₹399" on Swiggy on 3 Dec clears the floor by ₹0.55 and
is rejected.

---

## 3. Flags (all computed by code)

| Kind | Rule | Fires on |
|---|---|---|
| `missing_cost` | Cost blank on the date. Dish excluded from every promo; detail shows the last known cost. | 02/12: m02, m16 |
| `loses_money_at_full_price` | Full-price margin ≤ 0 on any platform. Detail gives the break-even price. | m16 every date. On 02/12 it uses the last known cost. |
| `cost_spike` | Cost up ≥ 15% vs the previous day with data. Detail names the ingredient that caused it (recipe × SKU diff). | 03/12: m07 +43% (tomato ₹34→₹72), m05 +15% (tomato +₹9.5, chicken ₹210→₹238 +₹6.2), m10 +16% (tomato +₹4.6, eggs ₹6.5→₹7 +₹1) |
| `thin_margin` | Full-price margin < 15% of price | m13 Coke (8%), m02 Mutton Biryani (14–15%) |
| `rejected_promo` | Every mechanic we considered and didn't use, with the number that killed it | CO_FUNDED, GOLD_EXTRA, FLAT_OFF, FREEBIE, BOGO on mains, ADS on Zomato, the "₹399" order offer |
| `stacking_risk` | Worst baskets the checker's definition leaves out | A ₹499 basket of only Rogan Josh with ₹50 off loses about ₹58 |

Exclusion rule: a dish whose cost jumped **≥ 30%** is kept out of promos for the day even if the maths passes,
because the price may still be moving. Dishes between 15% and 30% are flagged but can still be promoted if they
pass. Only m07 hits 30% (on 3 Dec).

m16 detail example: *"Mutton Rogan Josh costs ₹269.98 and sells for ₹349: −₹15.2 per order on Swiggy before any
discount. Break-even ₹370; ₹397 to clear the 5% floor. Reprice or pause it."*

---

## 4. The optimiser

### 4.1 Objective
1. **Hard constraints:** every promo ≥ floor + ₹5 on its worst case, with the whole plan stacked. Also:
   catalogue values only, ≤ 6 items per promo, one DOTD, never m13, no dish with missing cost, GOLD_EXTRA on
   Zomato only, ads ≤ ₹600 per day in total, no dish in two item-level promos.
2. **Maximise visibility points.** Use the catalogue's `visibility_score`, summed per platform the promo runs on.
3. **Tie-break:** no Gold (fewer stacking interactions), then lower order thresholds (more customers qualify), then the higher total worst-case margin (cheaper plan).
   *(Added during the build: without the threshold tie-break, Zomato got ₹499 when ₹399 is safe and matches its ₹398 average order.)*

### 4.2 Search (small, so exhaustive where it matters)
```
for gold in {0, 10, 20, 30}:                       # outer: Gold changes every Zomato margin
  for swiggy_offer in {none} ∪ best PERCENT_CAP / FLAT_OFF per threshold:   # (build) every % x cap tried
    for zomato_offer in {none} ∪ best PERCENT_CAP / FLAT_OFF per threshold:
       DOTD   = one dish, lowest % (visibility is a flat 5), most margin left
       BOGO   = up to 2 dishes that survive 2× food cost
       ITEM_PCT = deepest % where ≥ 2 hero dishes pass with everything above in place
       ADS    = Swiggy ₹300 test budget
       score the whole plan → keep the best
```
That's about 100 combinations, under a second. "Hero dishes" are Biryani, Curry, Rice, Dessert and Soup: things
people search for, not ₹29 rotis or Coke. The top seller (Chicken Biryani, about 40 per day) is never put at
≥ 40% off: it sells anyway, so a deep discount mostly gives away margin on orders we'd have got.

### 4.3 Why it isn't greedy (a trap the prototype actually hit)
The first version picked dish discounts first and order offers second. On 3 Dec it put **Butter Chicken at 40%
off**: paid ₹179.4, cost ₹116.98, a **65% food-cost ratio**. That's higher than Mutton Biryani's 58.7%, so Butter
Chicken became the thinnest dish, and **every order-level offer on both apps failed**. The plan quietly lost
8 visibility points. Choosing the order offer first, then fitting dish discounts under its `r*` ceiling, fixes this.

---

## 5. Expected output (from the prototype, verified with `check.py`)

### 5.1 1 Dec vs 3 Dec
| Promo | 01/12 | 03/12 | Worst case (01 → 03) |
|---|---|---|---|
| PERCENT_CAP Swiggy | 20% up to ₹50, above ₹499 | same | ₹37.9 → ₹34.8 (₹499 of Mutton Biryani) |
| PERCENT_CAP Zomato | 20% up to ₹50, above **₹399** | same | ₹30.0 → ₹27.5 (₹399 of Mutton Biryani) |
| DOTD | Egg Curry 40%, both | same | ₹48.3 → ₹41.7 (Egg Curry on Swiggy) |
| BOGO | Dal Tadka + Jeera Rice, both | same | ₹33.7 (BOGO Jeera Rice, Swiggy) |
| ITEM_PCT 40%, both | **Veg Biryani, Butter Chicken, Tomato Shorba, Gulab Jamun** | **Veg Biryani, Gulab Jamun** | ₹13.2 (Gulab Jamun on Swiggy, floor ₹2.7) |
| ADS | Swiggy ₹300 | same | — |
| `check.py` | 6 safe, 0 losing | 6 safe, 0 losing | |

**What changed and why** (this goes into the ITEM_PCT rationale):
- **Tomato Shorba out:** tomato ₹28 → ₹72/kg, cost +53% vs 1 Dec. It's flagged `cost_spike` and excluded.
- **Butter Chicken out:** its cost rose ₹15.7, mostly from tomato (+₹9.5), plus chicken ₹210 → ₹238 (+₹6.2). At 40% off its food-cost ratio is 65%, which would make it the
  worst basket for both order offers (§4.3).
- **The order offer is unchanged** because the thinnest dish, Mutton Biryani, moved only +1%. Margins are about
  ₹3 thinner.
- **Why ₹499 and not ₹399:** the "20% up to ₹75 above ₹399" style in the README earns **₹2.2 against a ₹19.95
  floor** on 3 Dec (₹399 of Mutton Biryani). Even ₹50 off at ₹399 is only ₹0.55 above the floor. ₹499 is also
  above Swiggy's ₹412 average order, so the offer nudges basket size up.

### 5.2 2 Dec: no mutton cost
- m02 and m16 are flagged `missing_cost` and never discounted (`check.py` would fail them anyway).
- **The trap:** if a missing cost is simply skipped, the thinnest dish becomes Paneer at 45.7%. The maths then
  "allows" much bigger offers, such as ₹75 off ₹299. Customers can still order Mutton Biryani, so that safety
  isn't real.
- **Our rule:** for the worst basket, use the last known cost (₹225.96 on 1 Dec). The 2 Dec plan therefore looks
  like 1 Dec.
- **Side effect:** `check.py` excludes the missing dish, so it prints a drift note: *"claimed ₹37.9, recomputed
  ₹46"*. That is intentional. We claim the more conservative number, and the rationale and flag say why. Still
  0 losing promos. (Decision: §9.1.)

### 5.3 Gold: considered, rejected
Gold 10% passes on its own (₹17.5 on a ₹199 Mutton Biryani basket). But it stacks on the Zomato order offer:
`₹50 + ₹49.9` off a ₹499 basket gives **₹6.3 against a ₹24.95 floor** *(build: the Zomato offer ended at ₹399, where Gold leaves −₹2.4)*. So Gold and the Zomato order offer can't
both run. Their visibility ties (4 vs 4). The tie-break drops Gold, because Gold also discounts every Gold
order, about 35% of Zomato orders. Gold 20% fails on its own. This becomes a `rejected_promo` flag with those numbers.

### 5.4 Ads (an honest grey zone)
- The platform's assumption is 8% click→order. That makes an ad-won order cost **₹75 on Swiggy** (₹6 CPC) and
  ₹87.5 on Zomato.
- A typical Swiggy order (₹412, November dish mix) leaves about ₹130 margin, so ads pay back per order.
- `check.py` judges ads against the **average dish margin** (about ₹63–76). By that measure ads never pay.
  The rationale says this openly.
- We recommend a **₹300 Swiggy test** (about 4 orders expected, break-even 2.3 at order margin) and reject
  Zomato ads. (Decision: §9.2.)

---

## 6. The LLM layer

**Input.** One call with a compact facts packet per promo, computed by code:
- the parameters;
- rupees off per order;
- margin left per order vs full price;
- the worst basket;
- November units per day for the dishes;
- what changed vs the previous day, with the ingredient that caused it;
- the relevant flags.

**Output contract.** A tool `submit_rationales`:
```json
{"rationales": [{"id": "P1", "text": "<= 550 chars, one paragraph"}]}
```
The system prompt tells the model to:
- use only numbers from the packet;
- say what it costs per order and what it does for visibility;
- add one insight the owner can't read off the spreadsheet;
- never suggest changing a promo.

**Validation, per rationale:**
1. `id` must be one we sent. Unknown IDs are ignored and logged.
2. Text must be 1–600 characters. We ask for ≤ 550 to leave headroom.
3. **Number grounding:** every ₹ or % figure in the text must appear in that promo's packet (±₹1). This catches
   invented numbers.
4. Promos with a missing or invalid rationale get a template rationale written by code.

**The loop and off-shape handling:**
- `max_tokens=2048`, passed explicitly; the wrapper's default of 1024 can truncate.
- If `stop_reason == "max_tokens"`, retry once and ask for shorter text.
- The wrapper has no `tool_choice`, so the model may answer in plain text. If there's no tool call, try to parse
  JSON from the text.
- If that also fails, send **one repair turn** listing the exact validation errors.
- Then stop. At most 2 model calls, and no unbounded loops.
- The mock's reply (`{"recommendations": [], "flags": [{"kind": "mock"}]}`) is a live example: it has no
  rationales, so we log "off-shape, ignored", use templates, and never merge its invalid `mock` flag. **So the
  "off-shape output" path is exercised even without a key.**
- Everything goes to the log on **stderr**, so `python -m promo.plan` prints clean JSON on stdout.

---

## 7. Code layout (`promo/plan.py`, the file we're meant to edit)

```
# 1. data       load_menu / load_costs / load_terms / load_sales, parse dd/mm/yyyy, unknown date -> ValueError
# 2. economics  fee, item_margin, thinnest_viable, evaluate_plan (stacking-aware, buffer)
# 3. flags      detect_flags(date) + cost driver attribution (recipes x SKU diff)
# 4. optimiser  candidates, joint search, rejected-promo reasons
# 5. narration  facts packet, SYSTEM_PROMPT, submit_rationales tool, validate, retry, template fallback
# 6. plan(date) assemble Plan, run PromoRecommendation.validate() on each, stderr summary
```

Plus `tests/test_plan.py` (pytest is already in `requirements.txt`):
- Our margins equal `check.py`'s on sample dishes and dates.
- `check.py` exits 0 for all three dates.
- m02 and m16 are never discounted on 02/12, and m13 never on any date.
- A fake `chat()` returning garbage, too-long text or invented numbers still gives a valid plan with template
  rationales.
- Plan is identical between mock and real mode except for the rationale text.

---

## 8. Recheck against every constraint

### `check.py`
| Constraint | Handled by | Verified |
|---|---|---|
| `plan(date).to_dict()` returns a `Plan` | §7, part 6 | ✅ prototype |
| `validate()`: ≤600 chars, valid platforms, DOTD has 1 item, GOLD on Zomato only, required fields | Optimiser builds only valid shapes, and we call `validate()` again before returning | ✅ |
| Item-level floor, with Gold compounded `(1−d)(1−g)` | §2 | ✅ 0 fails, 3 dates |
| BOGO `p(1−g)(1−fee) − 2c` | §2 | ✅ |
| Order-level worst basket: thinnest viable dish after item discounts, Gold added | §2, §4.3 | ✅ |
| GOLD_EXTRA judged at ₹199 | §5.3 | ✅ |
| FREEBIE subtracts the freebie's cost | §2 (rejected, but evaluated) | ✅ |
| Unknown item, `never_discount`, missing cost → fail | Eligibility filter | ✅ |
| CO_FUNDED always fails (rating 4.1 < 4.2) | Never recommended; `rejected_promo` flag | ✅ |
| ADS > ₹600 fails | We cap total ads at ₹600 (stricter) | ✅ |
| More than one DOTD fails | Exactly ≤ 1 | ✅ |
| Drift ±₹2 on the claimed worst case | Same formulas; 2 Dec differs on purpose (§5.2) | ✅ / ⚠ by design |
| Expected flags: m16 always; m02 and m16 on 02/12; m07 on 03/12 | §3 | ✅ all present |
| Exit 1 on any failure | — | ✅ exit 0 on all dates |

### README and `platform_terms.json`
| Requirement | Handled by |
|---|---|
| Margin per item, per platform, on the date | §2; the full table is printed to stderr and used in the facts packet |
| Promos from the catalogue, allowed values only | §4.1 |
| Never lose money on the worst basket, Gold stacked | §2, §4 + ₹5 buffer |
| Respect `never_discount`, ≤ 6 items per promo | §4.1 |
| One-paragraph rationale: cost per order + visibility purpose | §6 |
| Flags: missing or jumped cost, losing at full price, rejected promos and why | §3 |
| Output is a proposal; nothing goes live | No side effects; read-only |
| Commission on post-discount price; GST ignored; packaging already in cost | §2 |
| "Order-level offers apply to ANY basket"; "don't assume they stack politely" | §2, §4.3, `stacking_risk` flag |
| Plan changes between 1 and 3 Dec, and we can say why | §5.1 |
| What we do with the missing cost on 2 Dec | §5.2 |
| Rationales say something not on the spreadsheet | §6 (cause ingredient, typical-order margin, threshold vs average order) |
| Handling model output that doesn't fit the shape | §6 |
| README says `list[PromoRecommendation]` | We follow the code: `Plan` carries the flags too |

---

## 9. Decisions taken (approved before coding)

1. **2 Dec conservative cost** (§5.2): claim the last-known-cost worst case and accept the drift line from
   `check.py`? Taken: yes.
2. **Ads:** keep the ₹300 Swiggy test, or reject ads entirely? Taken: keep it, labelled as a test.
3. **Spike thresholds:** flag at ≥ 15%, exclude at ≥ 30%? These are judgement calls; the code names them as constants.
4. **Top-seller rule:** Chicken Biryani is never ≥ 40% off. Keep it?

---

## 10. Future work (not built now): learning from promo results

The idea: measure what each promo actually did to sales, and feed that back into which promos and dishes the
planner prefers.

- **Why not build it now:** the kit has no promo history (November sales have no promo column), so the code
  couldn't be tested. The brief also says finishing correctly beats doing more.
- **What we build now:** nothing beyond keeping preference in one place: `visibility()` in `plan.py` reads the
  catalogue's scores. A learned `priority()` would replace it (see README → Next iteration).
- **What would plug in later:**
  - **Baseline:** units for the same dish, same platform, same weekday, over the previous 4 weeks. November
    already supports this.
  - **Incremental margin** = `(promo-day units − baseline) × promo margin − baseline × discount given away`.
    The second term is the subsidy on orders we'd have got anyway. This is what shows when a deeper discount
    doesn't bring more buyers.
  - **Guardrails:** a minimum number of promo days before trusting a number; mark days with platform-side changes
    or holidays; rotate promos on alternate days, a cheap A/B test.
  - **Use:** multiply the visibility score by observed lift. Safety constraints never change, because learning
    only re-ranks options that are already safe.
