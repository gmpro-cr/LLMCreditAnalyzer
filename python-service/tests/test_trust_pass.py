"""Trust pass (2026-12-27): right company, right maths, honest verdict, traced figures.

Each test pins a failure found by reading live memos (Krsnaa, Kala) or the code.
"""
import copy

import pytest

import cam_v2
import cma
import decision
import grounding
import identity
import public_data
from credit_score import apply_caps, format_scorecard_md
from risk_flags import trend_flags
from tests.test_detailed_cam import DEEP, FAC, _fake_llm


def _deep(**rows):
    d = copy.deepcopy(DEEP)
    d["rows"].update(rows)
    return d


# ── identity ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a,b,expected", [
    ("Krsnaa Diagnostics Ltd", "Krsnaa Diagnostics Limited", "match"),
    ("ZF Steering Gear India Ltd", "Z F Steering Gear (India) Ltd", "match"),
    ("Larsen and Toubro", "Larsen & Toubro Ltd", "match"),
    ("Tata Steel", "Tata Steel Long Products Ltd", "partial"),
    ("Kala Private Limited", "Tatva Chintan Pharma Chem Ltd", "mismatch"),
    ("Kala Private Limited", "Kalana Ispat Ltd", "mismatch"),
    ("", "Tatva Chintan Pharma Chem Ltd", "unknown"),
])
def test_name_match(a, b, expected):
    assert identity.name_match(a, b) == expected


def test_unlisted_borrower_is_never_given_another_companys_accounts(monkeypatch):
    """Kala Private Limited was given Tatva Chintan's accounts by a web-search guess."""
    monkeypatch.setattr(public_data, "_screener_has_page", lambda slug: False)
    monkeypatch.setattr(public_data, "_screener_candidates", lambda q: [])
    assert public_data._resolve_slug("", "Kala Private Limited") is None
    monkeypatch.setattr(public_data, "_screener_candidates", lambda q: [{"name": "Kalana Ispat Ltd", "slug": "KALANA"}])
    assert public_data._resolve_slug("", "Kala Private Limited") is None


def test_listed_borrower_resolves_by_exact_name_not_first_hit(monkeypatch):
    monkeypatch.setattr(public_data, "_screener_has_page", lambda slug: False)
    monkeypatch.setattr(public_data, "_screener_candidates", lambda q: [
        {"name": "Tata Steel BSL Ltd", "slug": "TATASTLBSL"}, {"name": "Tata Steel Ltd", "slug": "TATASTEEL"}])
    assert public_data._resolve_slug("", "Tata Steel Limited") == "TATASTEEL"


def test_ticker_wins_and_a_company_name_is_not_treated_as_one(monkeypatch):
    monkeypatch.setattr(public_data, "_screener_has_page", lambda slug: slug == "KRSNAA")
    monkeypatch.setattr(public_data, "_screener_candidates", lambda q: [])
    assert public_data._resolve_slug("KRSNAA.NS", "Krsnaa Diagnostics Ltd") == "KRSNAA"
    assert public_data._resolve_slug("KRSNAA DIAGNOSTICS LTD", "") is None


def test_fetch_does_not_download_the_annual_report_unless_asked(monkeypatch):
    """Every fetch could download a 15-20 MB PDF to /tmp that nothing deleted."""
    calls = []
    monkeypatch.setattr(public_data, "fetch_stock_quote", lambda s: {})
    monkeypatch.setattr(public_data, "fetch_screener_financials", lambda s, n="": {})
    monkeypatch.setattr(public_data, "fetch_bse_annual_report", lambda s, n="": calls.append(s))
    public_data.fetch_all_public_data("KRSNAA", "Krsnaa")
    assert calls == []
    public_data.fetch_all_public_data("KRSNAA", "Krsnaa", with_annual_report=True)
    assert calls == ["KRSNAA"]


# ── maths ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["letter_of_credit", "bank_guarantee"])
def test_non_fund_based_limit_is_not_amortised_or_drawn(kind):
    c = cma.build(DEEP, {"type": kind, "amount_inr": 500_000_000})
    none = cma.build(DEEP, {"type": kind, "amount_inr": 0})
    assert c["facility"]["is_nfb"] and c["facility"]["annual_principal"] == 0
    assert c["projections"]["rows"][0]["total_debt"] == none["projections"]["rows"][0]["total_debt"]
    assert c["mpbf"]["proposed"] == 0


def test_new_loan_is_priced_at_its_own_rate_not_the_historic_cost_of_debt():
    """Kala: a 9% loan was projected at 4% because reported finance cost was low."""
    cheap = _deep(interest=[3] * 5)
    at = lambda r: cma.build(cheap, FAC, {"proposal": {"rate_pct": r}})["projections"]["rows"][0]  # noqa: E731
    assert at(12)["tl_interest"] == round(0.12 * (50 + 40) / 2, 2)
    assert at(12)["interest"] > at(6)["interest"]


def test_small_loan_interest_is_not_printed_as_nil():
    ctx = cam_v2.build_ctx({"deep": DEEP, "facility": {"type": "term_loan", "amount_inr": 10_000_000}}, "Co", "", {}, {}, {})
    assert cam_v2.repayment_table(ctx).splitlines()[2].split("|")[5].strip() != "Nil"


@pytest.mark.parametrize("fac", [FAC, {"type": "working_capital", "amount_inr": 50_000_000}])
def test_sensitivity_base_case_equals_the_projection(fac):
    c = cma.build(_deep(sales=[434, 424, 394, 383, 506]), fac)
    base, p = c["sensitivity"][0], c["projections"]["rows"][0]
    assert (base["dscr"], base["icr"], base["pat"]) == (p["dscr"], p["icr"], p["pat"])


# ── flags, caps ──────────────────────────────────────────────────────────────

def test_trend_flags_see_what_latest_year_ratios_miss():
    c = cma.build(_deep(cfo=[20, 28, 30, 25, 31], capex_fixed_assets=[-89, -203, -129, -76, -114],
                        ebitda=[250, 154, 204, 117, 252], debtor_days=[46, 55, 104, 141, 140]), FAC)
    titles = {f["title"] for f in trend_flags(c)}
    assert {"Negative Free Cash Flow", "Volatile Margins", "Lengthening Debtor Cycle"} <= titles
    assert trend_flags(cma.build(DEEP, FAC)) == []


def test_structural_negative_working_capital_is_not_a_high_flag():
    """HUL and Hero carried a High 'Low Liquidity' flag beside a Strong liquidity rating."""
    d = _deep(cash_conversion_cycle=[-60, -62, -70, -72, -89], st_borrowings=[0] * 5, borrowings=[30] * 5,
              trade_payables=[600, 650, 700, 760, 800], lt_borrowings=[20] * 5)
    ctx = cam_v2.build_ctx({"deep": d, "facility": FAC}, "Co", "", {}, {}, {})
    assert [f["severity"] for f in ctx["flags"] if f["ratio_key"] == "current_ratio"] == ["low"]


def test_grade_is_capped_and_says_why():
    sc = {"grade": "CG-1", "band": "Strong", "score": 87.0, "rated": True, "factors": [], "note": "n"}
    capped = apply_caps(sc, cma.build(DEEP, FAC), [{"severity": "high", "title": "High Debtor Days"}])
    assert capped["grade"] == "CG-3" and capped["uncapped_grade"] == "CG-1"
    assert "High Debtor Days" in format_scorecard_md(capped)
    assert apply_caps(sc, cma.build(DEEP, FAC), [])["grade"] == "CG-1"


# ── decision ─────────────────────────────────────────────────────────────────

def _ctx(deep=DEEP, fac=FAC, listed="Co Ltd", company="Co Ltd"):
    return cam_v2.build_ctx({"deep": deep, "facility": fac, "company_info": {"listed_name": listed}}, company, "", {}, {}, {})


def test_decision_supports_a_sound_borrower_but_keeps_conditions():
    d = _ctx()["decision"]
    assert d["stance"] == "supportable" and d["open_items"] > 0 and "still open" in d["headline"]


def test_decision_never_supports_a_borrower_that_cannot_service_debt():
    weak = _deep(ebitda=[60, 50, 45, 40, 30], pat=[5, 1, -8, -20, -40], pbt=[6, 1, -8, -20, -40])
    d = _ctx(weak)["decision"]
    assert d["stance"] == "not_supported" and any("DSCR" in r for r in d["reasons"])


def test_decision_is_withheld_when_accounts_belong_to_another_company():
    ctx = _ctx(listed="Tatva Chintan Pharma Chem Ltd", company="Kala Private Limited")
    assert ctx["decision"]["stance"] == "withheld" and ctx["scorecard"]["rated"] is False
    assert "Tatva Chintan" in cam_v2.snapshot_table(ctx)


def test_prompts_no_longer_order_an_approval():
    assert "must read 'Approve" not in " ".join(cam_v2.PROMPTS.values()) + cam_v2.RULES


def test_model_written_verdicts_are_removed_and_ours_is_used():
    def llm(prompt):
        return (_fake_llm(prompt)
                .replace("Commentary for recommendation.", "**Approve, subject to the conditions below**\n\nCommentary.")
                .replace("Commentary for executive_summary.", "Body.\n\n**Approve the proposed facility.**\n\nMore."))
    out = cam_v2.generate({"deep": DEEP, "facility": FAC, "company_info": {"listed_name": "Co Ltd"}}, "Co Ltd", "", {}, {}, {}, llm=llm)
    for k in ("recommendation", "executive_summary"):
        assert "Approve" not in out[k]["content"]
        assert out["_summary"]["decision"]["headline"] in out[k]["content"]


@pytest.mark.parametrize("text", [
    "Approved limits stand at ₹40 Cr.\n\n- Approval of the board is awaited.",
    "The board will approve the accounts in May.",
])
def test_verdict_strip_keeps_ordinary_sentences(text):
    assert decision.strip_verdicts(text) == text


# ── figure tracing ───────────────────────────────────────────────────────────

def test_grounding_traces_rounded_figures_and_lists_strays():
    src = "| Net sales | 1,234 | 94.0 |\n| DSCR | 1.73x |\nmargin 27.4%"
    r = grounding.check({"s": "Sales of ₹1,234 Cr, EBITDA ₹94 Cr at 27%, DSCR 1.73x; repayments of ₹777 Cr and ICR 9.99x."}, src)
    assert r["checked"] == 6 and [i["figure"] for i in r["untraced"]] == ["₹777 Cr", "9.99x"]
    assert r["untraced"][0]["section"] == "s" and "repayments" in r["untraced"][0]["excerpt"]


def test_no_automated_check_notes_inside_the_memo():
    """The committee copy carried '₹311 Cr ... but the proposed facility is ₹5 Cr' for MPBF headroom."""
    def llm(prompt):
        return _fake_llm(prompt).replace("Commentary for facility_assessment.", "The proposed facility needs repayments of ₹98,765 Cr.")
    out = cam_v2.generate({"deep": DEEP, "facility": FAC}, "Co", "", {}, {}, {}, llm=llm)
    body = "\n".join(v["content"] for k, v in out.items() if not k.startswith("_"))
    assert "Automated check" not in body and "Figure verification" not in body
    fc = out["_summary"]["figure_check"]
    assert fc["checked"] > 0 and any("98,765" in i["figure"] for i in fc["untraced"])


def test_misscaled_facility_is_reported_even_if_the_number_occurs_elsewhere():
    """A ₹1 Cr loan was once written up as ₹100 crore; '100' appears in almost any spread."""
    llm = lambda p: _fake_llm(p).replace("Commentary for facility_assessment.", "The proposed facility of ₹100 Cr is modest.")  # noqa: E731
    fac = {"type": "term_loan", "amount_inr": 10_000_000}
    out = cam_v2.generate({"deep": DEEP, "facility": fac}, "Co", "", {}, {}, {}, llm=llm)
    # Reported once, with the claims: that line also says what the case is for.
    fc = out["_summary"]["figure_check"]
    assert [c["issue"] for c in fc["claims"]] == ["The case is for ₹1 Cr, not ₹100 Cr"]
    assert not any(i["figure"].startswith("₹100") for i in fc["untraced"])


def test_partial_redraft_returns_its_own_figure_check():
    out = cam_v2.generate({"deep": DEEP, "facility": FAC}, "Co", "", {}, {}, {}, llm=_fake_llm, only=["risk_summary"])
    assert out["risk_summary"]["figure_check"]["checked"] >= 1


# ── found by reading the regenerated memos ───────────────────────────────────

def _negative_net_worth():
    d = _deep()
    for k in ("net_worth", "reserves"):
        if k in d["rows"]:
            d["rows"][k] = [-900] * 5
    return cam_v2.build_ctx({"deep": d, "facility": FAC}, "Co", "", {}, {}, {})


def test_negative_net_worth_never_passes_a_leverage_covenant():
    """Vodafone Idea: TOL/TNW of -6.36x was marked 'Complied' against <= 3.00x."""
    ctx = _negative_net_worth()
    assert ctx["cma"]["actuals"][-1]["net_worth"] < 0
    rows = {r.split("|")[1].strip(): r for r in cam_v2.covenant_test_table(ctx).splitlines()}
    for k in ("TOL/TNW <= 3.00x", "Debt/Equity <= 2.00x"):
        assert "Not complied" in rows[k] and "negative" in rows[k].lower()
    assert ctx["decision"]["stance"] == "not_supported"


def test_negative_ebitda_never_passes_the_debt_ebitda_covenant():
    ctx = cam_v2.build_ctx({"deep": _deep(ebitda=[-5] * 5), "facility": FAC}, "Co", "", {}, {}, {})
    row = next(r for r in cam_v2.covenant_test_table(ctx).splitlines() if "EBITDA" in r)
    assert "Not complied" in row


def test_stress_breaches_are_listed_for_the_model():
    """Krsnaa's draft called 1.29x a breach of 1.25x: the split is now computed, not left to the model."""
    ctx = cam_v2.build_ctx({"deep": DEEP, "facility": FAC}, "Co", "", {}, {}, {})
    ctx["cma"]["sensitivity"] = [{"scenario": s, "sales": 1, "ebitda": 1, "pat": 1, "icr": 2, "dscr": d}
                                 for s, d in (("Base case", 1.41), ("Sales -10%", 1.29), ("Sales -15%", 1.23))]
    text = cam_v2.build_context(ctx)
    assert "Below 1.25x: Sales -15% (1.23x)" in text and "At or above 1.25x: Sales -10% (1.29x)" in text


def test_negative_rupees_and_flag_periods_read_properly():
    out = cam_v2.generate({"deep": _negative_net_worth()["fin"]["deep"], "facility": FAC}, "Co", "", {}, {}, {}, llm=_fake_llm)
    text = "\n".join(v["content"] for k, v in out.items() if not k.startswith("_")) + str(out["_summary"]["decision"])
    assert "₹-" not in text and "-₹890 Cr" in text and "99.00x" not in text
    c = cma.build(_deep(cfo=[10] * 5, capex_fixed_assets=[-50] * 5), FAC)
    fcf = next(f for f in trend_flags(c) if f["title"] == "Negative Free Cash Flow")
    assert "FY24" in fcf["description"] and "FY26" in fcf["description"]


def test_debt_free_borrower_is_not_rated_as_99x_levered():
    """`0.0 or 99` turned no debt at all into the worst possible leverage."""
    d = _deep(borrowings=[0] * 5, lt_borrowings=[0] * 5, st_borrowings=[0] * 5, lease_liabilities=[0] * 5)
    lev = cma.build(d, FAC)["assessment"]["leverage"]
    assert "0.00x" in lev["basis"] and "99" not in lev["basis"] and lev["rating"] != "Weak"


# ── cases saved before the source company was recorded ───────────────────────

_TATVA_URL = "https://www.screener.in/company/TATVA/consolidated/"


def test_older_case_gets_its_source_company_looked_up(monkeypatch):
    fin = {"deep": {**DEEP, "url": _TATVA_URL}, "facility": FAC, "company_info": {"name": "Kala Private Limited"}}
    monkeypatch.setattr(public_data, "_screener_page", lambda s: "<h1>Tatva Chintan Pharma Chem Ltd</h1>" if s == "TATVA" else None)
    public_data.ensure_listed_name(fin)
    ctx = cam_v2.build_ctx(fin, "Kala Private Limited", "", {}, {}, {})
    assert ctx["entity"]["status"] == "mismatch" and ctx["decision"]["stance"] == "withheld"


def test_unconfirmed_source_is_referred_never_supported(monkeypatch):
    fin = {"deep": {**DEEP, "url": _TATVA_URL}, "facility": FAC}

    def busy(_slug):
        raise public_data.SourceBusy("429")
    monkeypatch.setattr(public_data, "_screener_page", busy)
    public_data.ensure_listed_name(fin)
    d = cam_v2.build_ctx(fin, "Kala Private Limited", "", {}, {}, {})["decision"]
    assert d["stance"] == "refer" and "TATVA" in d["reasons"][0]


def test_withheld_heading_and_rm_placeholder_read_cleanly():
    fin = {"deep": DEEP, "facility": FAC, "company_info": {"listed_name": "Tatva Chintan Pharma Chem Ltd"}}
    llm = lambda p: _fake_llm(p).replace("Commentary for industry_analysis.", "Exports `[RM to provide: export share]`.")  # noqa: E731
    out = cam_v2.generate(fin, "Kala Private Limited", "", {}, {}, {}, llm=llm)
    assert "Recommendation: No recommendation" not in out["recommendation"]["content"]
    assert "Exports [RM to provide: export share]." in out["industry_analysis"]["content"]


def test_private_limited_borrower_is_not_the_listed_company():
    """A private limited company cannot be listed: same name, different legal entity."""
    from identity import name_match
    assert name_match("Krsnaa Diagnostics Private Limited", "Krsnaa Diagnostics Ltd") == "partial"
    assert name_match("Krsnaa Diagnostics Pvt. Ltd.", "Krsnaa Diagnostics Ltd") == "partial"
    assert name_match("Krsnaa Diagnostics Limited", "Krsnaa Diagnostics Ltd") == "match"


def test_nil_net_worth_caps_the_grade():
    from credit_score import apply_caps
    sc = apply_caps({"rated": True, "grade": "CG-1", "band": "", "score": 90}, {"actuals": [{"net_worth": 0.0}]}, [])
    assert sc["grade"] == "CG-8"
