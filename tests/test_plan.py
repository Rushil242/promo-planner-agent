"""Tests for promo/plan.py. Run from the kit root:  python -m pytest -q

They run offline: the model is the kit's mock, or a fake `chat` patched in per test.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import promo.plan as P                                   # noqa: E402
from promo.llm import LLMResponse                        # noqa: E402
from promo.models import FLAG_KINDS                      # noqa: E402

DATES = ["01/12/2026", "02/12/2026", "03/12/2026"]
_spec = importlib.util.spec_from_file_location("kit_check", ROOT / "check.py")
CHECK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CHECK)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


@pytest.fixture(scope="module")
def plans():
    os.environ.pop("ANTHROPIC_API_KEY", None)
    return {d: P.plan(d).to_dict() for d in DATES}


# --- the official checker -------------------------------------------------------------------------------------
@pytest.mark.parametrize("date", DATES)
def test_check_py_passes(date):
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    out = subprocess.run([sys.executable, "check.py", date], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "0 losing/invalid promos" in out.stdout
    assert "unflagged" not in out.stdout


# --- our arithmetic agrees with check.py's ---------------------------------------------------------------------
@pytest.mark.parametrize("date", ["01/12/2026", "03/12/2026"])
def test_worst_cases_match_checker(plans, date):
    recs = plans[date]["recommendations"]
    costs = CHECK.costs_on(date)
    item_disc = {}
    for r in recs:
        if r["promo_code"] in ("ITEM_PCT", "DOTD"):
            for i in r["items"]:
                item_disc[i] = max(item_disc.get(i, 0), r["discount_pct"])
    gold = max([r["discount_pct"] for r in recs if r["promo_code"] == "GOLD_EXTRA"] or [0])
    for r in recs:
        w, _, probs = CHECK.check(r, costs, item_disc, gold)
        assert not probs, (r["promo_code"], probs)
        if w is not None:
            assert abs(w - r["worst_case_margin_inr"]) < 0.1, (r["promo_code"], w, r["worst_case_margin_inr"])


def test_missing_cost_day_is_more_conservative_than_checker(plans):
    """On 02/12 we assume mutton at its last known cost; check.py skips it. Our claim must never be the rosier one."""
    recs = plans["02/12/2026"]["recommendations"]
    costs = CHECK.costs_on("02/12/2026")
    item_disc = {i: r["discount_pct"] for r in recs if r["promo_code"] in ("ITEM_PCT", "DOTD") for i in r["items"]}
    for r in recs:
        w, _, probs = CHECK.check(r, costs, item_disc, 0)
        assert not probs
        if w is not None:
            assert r["worst_case_margin_inr"] <= w + 0.1


def test_skipping_missing_cost_would_have_allowed_a_bigger_offer():
    """The trap on 02/12: drop mutton from the worst basket and Rs 75 off Rs 299 looks safe. With it, it is not."""
    ctx = P.load_ctx("02/12/2026")
    r = P._rec("FLAT_OFF", ["swiggy"], flat_off_inr=75, min_order_inr=299)
    assert not P.all_ok(ctx, [r])
    ctx.worst_costs = dict(ctx.costs)                     # what a naive planner would do
    assert P.all_ok(ctx, [r])


# --- policy and catalogue ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("date", DATES)
def test_policy_and_catalogue(plans, date):
    terms = json.loads((ROOT / "data" / "platform_terms.json").read_text())
    pt = {p["code"]: p for p in terms["promo_types"]}
    pol = terms["restaurant_policy"]
    recs = plans[date]["recommendations"]
    costs = CHECK.costs_on(date)
    assert sum(r["promo_code"] == "DOTD" for r in recs) <= 1
    assert sum(r["daily_budget_inr"] or 0 for r in recs if r["promo_code"] == "ADS") <= pol["max_ad_spend_per_day_inr"]
    seen = []
    for r in recs:
        assert r["promo_code"] != "CO_FUNDED"
        assert len(r["items"]) <= pol["max_items_in_one_promo"]
        assert not set(r["items"]) & set(pol["never_discount"])
        assert all(costs[i] is not None for i in r["items"])
        assert set(r["platforms"]) <= set(pt[r["promo_code"]]["platforms"])
        for fld, allowed in (("discount_pct", "allowed_discounts_pct"), ("cap_inr", "allowed_caps_inr"),
                             ("min_order_inr", "allowed_min_order_inr"), ("flat_off_inr", "allowed_flat_off_inr")):
            if r.get(fld) is not None and allowed in pt[r["promo_code"]]:
                assert r[fld] in pt[r["promo_code"]][allowed], (r["promo_code"], fld, r[fld])
        if r["promo_code"] in ("ITEM_PCT", "DOTD", "BOGO", "FREEBIE"):
            seen += r["items"]
        assert 0 < len(r["rationale"]) <= 600
    assert len(seen) == len(set(seen)), "a dish appears in two dish-level promos"


@pytest.mark.parametrize("date,expected", [
    ("01/12/2026", {("m16", "loses_money_at_full_price")}),
    ("02/12/2026", {("m02", "missing_cost"), ("m16", "missing_cost"), ("m16", "loses_money_at_full_price")}),
    ("03/12/2026", {("m16", "loses_money_at_full_price"), ("m07", "cost_spike")}),
])
def test_expected_flags(plans, date, expected):
    flags = plans[date]["flags"]
    got = {(f["item_id"], f["kind"]) for f in flags}
    assert expected <= got
    assert all(f["kind"] in FLAG_KINDS for f in flags)
    assert any(f["kind"] == "rejected_promo" and "CO_FUNDED" in f["detail"] for f in flags)


def test_plan_changes_between_1_and_3_dec(plans):
    items = lambda d: {i for r in plans[d]["recommendations"] if r["promo_code"] == "ITEM_PCT" for i in r["items"]}
    assert {"m05", "m07"} <= items("01/12/2026")
    assert not {"m05", "m07"} & items("03/12/2026")      # butter chicken breaks the worst basket; shorba spiked
    summary = next(f["detail"] for f in plans["03/12/2026"]["flags"] if f["kind"] == "other")
    assert "Butter Chicken" in summary and "Tomato Shorba" in summary


def test_greedy_trap_is_avoided():
    """Butter Chicken at 40% passes alone on 03/12 but would become the worst basket for the order offers."""
    core = P.plan_core("03/12/2026")
    item = next(r for r in core.recs if r["promo_code"] == "ITEM_PCT")
    trial = P._with(core.recs, "ITEM_PCT", items=item["items"] + ["m05"])
    assert P.all_ok(core.ctx, [r for r in trial if r["promo_code"] == "ITEM_PCT"])
    assert not P.all_ok(core.ctx, trial)


def test_bad_dates():
    with pytest.raises(ValueError):
        P.plan("2026-12-03")
    with pytest.raises(ValueError):
        P.plan("04/12/2026")


# --- the model layer ---------------------------------------------------------------------------------------------
def _fake(replies):
    calls = []

    def chat(system, messages, tools=None, max_tokens=1024):
        calls.append(messages)
        return replies[min(len(calls), len(replies)) - 1]
    return chat, calls


def _tool(rationales, stop="tool_use"):
    call = {"id": "tu_1", "name": "submit_rationales", "input": {"rationales": rationales}}
    return LLMResponse(text="", tool_calls=[call], stop_reason=stop, raw_content=[{"type": "tool_use", **call}])


def test_good_model_output_is_used(monkeypatch):
    good = "Egg Curry at Rs 113.4 still keeps Rs 41.7 an order, and the home feed is the best slot on either app."
    chat, calls = _fake([_tool([{"id": "P1", "text": good}])])
    monkeypatch.setattr(P, "chat", chat)
    p = P.plan("03/12/2026")
    assert p.recommendations[0].rationale == good
    assert len(calls) == 2                                 # repair turn asked only for the missing ids
    repair = calls[1][-1]["content"][0]
    assert repair["type"] == "tool_result" and repair["tool_use_id"] == "tu_1" and "P2" in repair["content"]


def test_invented_numbers_too_long_and_unknown_ids_fall_back(monkeypatch):
    bad = [{"id": "P1", "text": "You keep Rs 999 an order."},          # number not in the facts
           {"id": "P2", "text": "x" * 700},                              # too long
           {"id": "P99", "text": "hello"},                               # unknown id
           "not even a dict"]
    chat, calls = _fake([_tool(bad)])
    monkeypatch.setattr(P, "chat", chat)
    p = P.plan("03/12/2026")
    assert len(calls) == 2
    for r in p.recommendations:
        assert "999" not in r.rationale and len(r.rationale) <= 600 and not r.validate()


@pytest.mark.parametrize("reply", [
    LLMResponse(text="Sure! Here are some ideas...", tool_calls=[], stop_reason="end_turn"),
    LLMResponse(text='{"rationales": [{"id": "P1", "text": "trunc', tool_calls=[], stop_reason="max_tokens"),
    LLMResponse(text='{"recommendations": [], "flags": [{"item_id": "", "kind": "mock", "detail": "x"}]}',
                tool_calls=[], stop_reason="end_turn"),
])
def test_off_shape_replies_never_break_the_plan(monkeypatch, plans, reply):
    chat, calls = _fake([reply])
    monkeypatch.setattr(P, "chat", chat)
    p = P.plan("03/12/2026").to_dict()
    assert len(calls) == P.MAX_LLM_CALLS
    assert all(f["kind"] != "mock" for f in p["flags"])
    strip = lambda d: [{k: v for k, v in r.items() if k != "rationale"} for r in d["recommendations"]]
    assert strip(p) == strip(plans["03/12/2026"])          # the model cannot change the promos


def test_model_exception_is_not_fatal(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(P, "chat", boom)
    p = P.plan("01/12/2026")
    assert p.recommendations and all(r.rationale for r in p.recommendations)


def test_text_json_without_tool_call_is_accepted(monkeypatch):
    txt = json.dumps({"rationales": [{"id": "P1", "text": "Egg Curry keeps Rs 41.7 an order at 40% off."}]})
    chat, _ = _fake([LLMResponse(text="Here you go:\n" + txt, tool_calls=[], stop_reason="end_turn")])
    monkeypatch.setattr(P, "chat", chat)
    assert P.plan("03/12/2026").recommendations[0].rationale == "Egg Curry keeps Rs 41.7 an order at 40% off."


# --- regressions from the independent review -------------------------------------------------------------------
def test_non_string_ids_and_texts_do_not_crash(monkeypatch):
    chat, _ = _fake([_tool([{"id": ["P1"], "text": "hi"}, {"id": {"x": 1}, "text": 5}, {"id": "P1", "text": ["no"]}])])
    monkeypatch.setattr(P, "chat", chat)
    p = P.plan("03/12/2026")
    assert all(r.rationale and not r.validate() for r in p.recommendations)


@pytest.mark.parametrize("text", [
    "You will earn Rs 2026 extra today.",          # the year, not a fact
    "You keep 999 rupees an order.",               # bare number without Rs
    "Costs you about Rs 777 extra.",
])
def test_grounding_rejects_invented_figures(text):
    core = P.plan_core("03/12/2026")
    pk = P.facts_packet(core, 3, {})
    names = [d["dish"] for d in pk.get("dishes", [])]
    ok, _ = P.check_rationale(text, P._leaf_numbers(pk, names), names)
    assert ok is None


def test_grounding_accepts_rounded_real_figures():
    core = P.plan_core("03/12/2026")
    pk = P.facts_packet(core, 0, {})                     # Deal of the Day, Egg Curry
    names = [d["dish"] for d in pk["dishes"]]
    text = "Egg Curry drops to Rs 113 on 3 Dec (40% off) and still keeps about Rs 42 an order."
    ok, why = P.check_rationale(text, P._leaf_numbers(pk, names), names)
    assert ok, why


def test_truncated_reply_restarts_with_bigger_budget(monkeypatch):
    budgets = []
    replies = [_tool([{"id": "P1", "text": "Egg Curry keeps Rs 41.7 an order."}], stop="max_tokens"),
               _tool([{"id": f"P{k}", "text": "Fixed."} for k in range(2, 7)])]

    def chat(system, messages, tools=None, max_tokens=1024):
        budgets.append((max_tokens, len(messages)))
        return replies[len(budgets) - 1]
    monkeypatch.setattr(P, "chat", chat)
    p = P.plan("03/12/2026")
    assert budgets == [(P.LLM_MAX_TOKENS, 1), (2 * P.LLM_MAX_TOKENS, 3)]
    assert p.recommendations[0].rationale == "Egg Curry keeps Rs 41.7 an order."   # complete entry kept
    assert all(r.rationale == "Fixed." for r in p.recommendations[1:])


def test_uncapped_percent_offers_are_searched_and_explained():
    """10% up to Rs 50 above Rs 299 is safe on Swiggy on 03/12; it is rejected because the average order qualifies."""
    ctx = P.load_ctx("03/12/2026")
    r = P._rec("PERCENT_CAP", ["swiggy"], discount_pct=10, cap_inr=50, min_order_inr=299)
    assert P.all_ok(ctx, [r])
    flags = P.plan_core("03/12/2026").flags
    assert any(f.kind == "rejected_promo" and "above Rs 399 on swiggy" in f.detail and "average swiggy order" in f.detail for f in flags)


def test_uncapped_percent_offer_checks_the_basket_where_the_cap_bites():
    ctx = P.load_ctx("03/12/2026")
    ev = P.evaluate(ctx, [P._rec("PERCENT_CAP", ["swiggy"], discount_pct=10, cap_inr=150, min_order_inr=299)])[0]
    assert ev.ok                                          # both the Rs 299 and the Rs 1500 basket clear the floor


def test_bogo_dish_counts_in_the_worst_basket():
    ctx = P.load_ctx("03/12/2026")
    ctx.worst_costs["m12"] = 27.0                         # 2 x 27 / 89 = 61% > Mutton Biryani's 58.7%
    assert P.thinnest(ctx, "swiggy", {})[0] == "m02"
    assert P.thinnest(ctx, "swiggy", {}, frozenset({"m12"}))[0] == "m12"


def test_order_offers_are_conditional_on_the_loss_making_dish(plans):
    flag = next(f for f in plans["03/12/2026"]["flags"] if f["item_id"] == "m16" and f["kind"] == "loses_money_at_full_price")
    assert "approve the order offers only together with the price fix" in flag["detail"]
    for r in plans["03/12/2026"]["recommendations"]:
        if r["promo_code"] == "PERCENT_CAP":
            assert "Mutton Rogan Josh" in r["rationale"]
