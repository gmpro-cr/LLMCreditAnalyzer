"""Missing-year growth and commentary claims (2027-01-02 audit of nine saved memos).

Every wrong sentence here is the pattern of one found in a memo whose figures all traced to the source."""
import copy

import pytest

import cam_v2
import claims
import cma
import public_data
from tests.test_detailed_cam import DEEP, FAC, _fake_llm


# ── a missing year ───────────────────────────────────────────────────────────

def _gap():
    """FY24 absent from the consolidated accounts (Sanghvi Movers)."""
    d = copy.deepcopy(DEEP)
    d["years"] = ["Mar 2021", "Mar 2022", "Mar 2023", "Mar 2025", "Mar 2026"]
    d["rows"].update(sales=[224, 335, 456, 782, 1070], ebitda=[87, 138, 257, 330, 400])
    return d


def test_growth_uses_dates_not_row_count():
    c = cma.build(_gap(), FAC)
    assert [a["sales_growth"] for a in c["actuals"]] == [None, 49.6, 36.1, None, 36.8]
    a = c["projections"]["assumptions"]
    assert (a["hist_cagr_pct"], a["cagr_years"]) == (32.9, 3)
    assert a["ebitda_margin_pct"] == 39.8 and a["avg_label"] == "average of FY25 and FY26"
    assert "3-yr sales CAGR 32.9%" in c["assessment"]["sales"]["basis"] and cma.missing_years(c["actuals"]) == ["FY24"]


def test_the_gap_is_stated_in_the_memo_and_requested():
    out = cam_v2.generate({"deep": _gap(), "facility": FAC}, "Co", "", {}, {}, {}, llm=_fake_llm)
    assert "FY24 is missing" in out["financial_analysis"]["content"]
    assert any("FY24" in i["item"] for i in out["_info_requests"])
    assert any("FY24" in w for w in out["_summary"]["decision"]["watch"])


def test_complete_years_are_unchanged():
    c = cma.build(DEEP, FAC)
    assert c["projections"]["assumptions"]["cagr_years"] == 3 and cma.missing_years(c["actuals"]) == []
    assert cma.avg_label(c["actuals"]) == "3-yr average"


def test_latest_year_after_a_gap_has_no_yoy():
    d = _gap()
    d["years"] = ["Mar 2020", "Mar 2021", "Mar 2022", "Mar 2023", "Mar 2026"]
    c = cma.build(d, FAC)
    assert cma.missing_years(c["actuals"]) == ["FY24", "FY25"]
    assert "latest YoY not available" in c["assessment"]["sales"]["basis"]


def test_two_years_are_not_called_a_three_year_cagr():
    d = {"years": ["Mar 2025", "Mar 2026"], "rows": {"sales": [100, 110], "ebitda": [10, 11]}}
    assert cma.build(d, FAC)["assessment"]["sales"]["basis"].startswith("1-yr sales CAGR 10.0%")


@pytest.mark.parametrize("a,b,ok", [("Mar 2025", "Mar 2026", True), ("Dec 2022", "Mar 2024", True), ("Mar 2023", "Mar 2025", False), ("x", "y", True)])
def test_a_changed_year_end_is_not_a_missing_year(a, b, ok):
    assert cma.consecutive(a, b) is ok


# ── claims ───────────────────────────────────────────────────────────────────

def _ctx():
    d = copy.deepcopy(DEEP)
    d["rows"].update(sales=[10461, 12910, 15682, 15123, 16812], pat=[1077, 508, 910, 913, 1089], interest=[160, 299, 491, 417, 323],
                     borrowings=[5972, 7313, 7948, 6698, 7309], cfo=[506, 1294, 1664, 1796, 1487], capex_fixed_assets=[-964, -970, -1500, -1443, -1113],
                     depreciation=[730, 736, 848, 700, 971])
    d["standalone"] = {"years": d["years"], "rows": {"sales": [6255, 7573, 8969, 8844, 8396], "pat": [1078, 1045, 1425, 1322, 819], "interest": [107, 213, 287, 250, 182]}}
    d["quarters"] = {"periods": ["Jun 2025", "Sep 2025", "Dec 2025", "Mar 2026", "Jun 2026"],
                     "rows": {"sales": [3909, 4032, 4343, 4528, 4640], "opm_pct": [27, 29, 26, 28, 25]}}
    fin = {"deep": d, "facility": FAC, "company_info": {"name": "Bharat Forge Ltd"},
           "peer_self_metrics": {"sales_qtr_cr": 2347, "np_qtr_cr": 321}, "peers": [{"name": "Bosch", "screenerData": {"sales_qtr_cr": 5842}}]}
    return cam_v2.build_ctx(fin, "Bharat Forge Ltd", "", {}, {}, {})


def run(text, section="financial_analysis"):
    return claims.check({section: text}, _ctx())


WRONG = [
    ("growth", "Net sales of ₹16,812 Cr in FY26 (up 11.2% YoY from ₹15,682 Cr in FY24)."),
    ("growth", "Net sales of ₹16,812 Cr in FY26 (up 11.2% YoY from ₹15,682 Cr in FY24), supported by an EBITDA margin of 17.4%."),
    ("growth", "Strong market demand: net sales reached ₹16,812 Cr, a 3-year CAGR of 14.0%."),
    ("growth", "Sales rose at a 5-yr CAGR of 9.2%."),
    ("growth", "The 3-year sales CAGR of 14.0% is strong."),
    ("growth", "Net sales were ₹15,123 Cr in FY26."),
    ("basis", "Standalone net sales reached ₹16,812 Cr in FY26."),
    ("basis", "The group reported consolidated PAT of ₹819 Cr."),
    ("basis", "Interest costs were ₹182 Cr in FY26."),
    ("basis", "Standalone net sales were ₹8,396 Cr in FY26, a YoY growth of 11.2%."),
    ("direction", "Free cash flow turned positive at ₹374 Cr in FY26."),
    ("direction", "PAT turned positive in FY26."),
    ("direction", "Net sales fell in FY24, followed by a recovery to ₹15,123 Cr in FY25."),
    ("direction", "Total debt declined from ₹6,698 Cr in FY25 to ₹7,309 Cr in FY26."),
    ("direction", "Cash accruals have been consistently positive and growing."),
    ("direction", "Leverage is mitigated by steady debt reduction."),
    ("direction", "EBITDA margin stood at 25.0%, flat against the March 2026 run-rate."),
    ("direction", "It delivers a ROCE of 12.7%, which trails Dr Lal (28.0%), while remaining ahead of Nephrocare (15.3%)."),
]


@pytest.mark.parametrize("kind,text", WRONG)
def test_wrong_claims_are_reported(kind, text):
    got = run(text, "industry_analysis" if "ROCE" in text else "financial_analysis")
    assert any(c["kind"] == kind for c in got), got


RIGHT = [
    "Net sales of ₹16,812 Cr in FY26 (up 11.2% YoY from ₹15,123 Cr in FY25).",
    "Net sales expanded from ₹10,461 Cr in FY22 to ₹15,682 Cr in FY24 before moderating to ₹15,123 Cr in FY25, and recovering to ₹16,812 Cr in FY26 (an 11.2% YoY increase).",
    "Sales grew at a 3-yr CAGR of 9.2%.",
    "Net sales grew from ₹10,461 Cr in FY22 to ₹16,812 Cr in FY26, though latest YoY growth was 11.2%.",
    "Standalone net sales fell 5.1% YoY to ₹8,396 Cr in FY26, against consolidated net sales of ₹16,812 Cr.",
    "The standalone PAT of ₹819 Cr compares with consolidated PAT of ₹1,089 Cr in FY26.",
    "Free cash flow turned positive at ₹324 Cr in FY23.",
    "Total debt rose from ₹6,698 Cr in FY25 to ₹7,309 Cr in FY26.",
    "Interest fell from ₹417 Cr in FY25 to ₹323 Cr in FY26.",
    "Operating cash flow has been consistently positive.",
    "EBITDA margin stood at 25.0% in June 2026, down from 28.0% in March 2026.",
    "Projected cash accruals rise steadily through FY31E.",
    "Industrial revenue was ₹4,064 Cr in FY26, up 4% YoY.",
    "ROCE of 12.7% trails Dr Lal (28.0%) and is ahead of Metro (9.1%).",
]


@pytest.mark.parametrize("text", RIGHT)
def test_correct_claims_are_left_alone(text):
    assert run(text, "industry_analysis" if "ROCE" in text else "financial_analysis") == []


def test_peer_row_on_another_basis_is_labelled_and_checked():
    """A group that lost ₹90 Cr was praised for a 13.7% standalone margin."""
    ctx = _ctx()
    assert "₹2,347 Cr" in cam_v2.peer_basis_note(ctx) and "standalone" in cam_v2.peer_basis_note(ctx)
    assert "₹2,347 Cr" in cam_v2.build_context(ctx)
    assert [c["kind"] for c in run("The PAT margin of 13.7% is the highest among peers.", "peer_comparison")] == ["basis"]
    assert run("The standalone PAT margin of 13.7% is below that of Sona.", "peer_comparison") == []


def test_claims_reach_the_case_summary_but_not_the_memo():
    llm = lambda p: _fake_llm(p).replace("Commentary for leverage_debt.", "Mitigated by steady debt reduction.")  # noqa: E731
    d = copy.deepcopy(DEEP)
    out = cam_v2.generate({"deep": d, "facility": FAC}, "Co", "", {}, {}, {}, llm=llm)
    got = out["_summary"]["figure_check"]["claims"]
    assert [(c["section"], c["kind"]) for c in got] == [("leverage_debt", "direction")]
    assert got[0]["issue"] not in out["leverage_debt"]["content"]
    assert out["leverage_debt"]["figure_check"]["claims"] == got


def test_lenders_and_empty_cases_do_not_crash():
    assert claims.check({"a": "PAT turned positive."}, cam_v2.build_ctx({"deep": {}, "facility": FAC}, "Co", "", {}, {}, {})) == []


def test_legacy_cagr_spans_the_real_years():
    assert cma.years_between("Mar 2022", "Mar 2026") == 4.0 and public_data.years_between is cma.years_between


def test_turned_positive_across_a_missing_year():
    """First live redraft: FY24 absent, so "turning positive in FY25" had no prior year to test and passed."""
    ctx = cam_v2.build_ctx({"deep": {**_gap(), "rows": {**_gap()["rows"], "pat": [-22, 29, 112, 157, 184]}}, "facility": FAC}, "Co", "", {}, {}, {})
    got = claims.check({"financial_analysis": "PAT turning positive at ₹157 Cr in FY25 and rising to ₹184 Cr in FY26."}, ctx)
    assert [c["issue"] for c in got] == ["PAT was already positive in FY23 (₹112 Cr)"]
    assert claims.check({"financial_analysis": "PAT turned positive at ₹29 Cr in FY22."}, ctx) == []


# ── commentary against the memo's own tables ─────────────────────────────────

def _table_ctx(**rows):
    d = copy.deepcopy(DEEP)
    d["rows"].update(rows)
    return cam_v2.build_ctx({"deep": d, "facility": FAC}, "Co", "", {}, {}, {})


def _say(text, ctx, section="leverage_debt"):
    return [(c["kind"], c["issue"]) for c in claims.check({section: text}, ctx)]


@pytest.fixture
def tight():
    """Current ratio below 1.33x, everything else complied (Bharat Forge)."""
    ctx = _ctx()
    ctx["ratios"] = {"tol_tnw": 1.32, "debt_equity": 0.76, "dscr": 2.9, "interest_coverage": 9.0, "current_ratio": 1.05, "debt_ebitda": 2.51}
    return ctx


@pytest.mark.parametrize("text", [
    "All financial covenants are comfortably met, and accruals ensure debt servicing.",
    "The company maintains rigorous adherence to all financial covenants.",
    "Existing debt cushions comply with all standard financial covenants.",
])
def test_all_covenants_met_is_checked_against_the_table(tight, text):
    assert _say(text, tight) == [("table", "Not all are met: Current Ratio is 1.05x against a minimum of 1.33x")]
    tight["ratios"]["current_ratio"] = 1.5
    assert _say(text, tight) == []


@pytest.mark.parametrize("text", [
    "All standard covenants are met except one. The current ratio of 1.05x is below the 1.33x benchmark.",
    "Obtain confirmation of compliance with all existing bank covenants.",
    "Total debt/EBITDA of 2.51x and TOL/TNW of 1.32x comply with standard covenants.",
])
def test_disclosed_or_partial_covenant_statements_pass(tight, text):
    assert _say(text, tight) == []


@pytest.mark.parametrize("text,bad", [
    ("The current ratio of 1.05x comfortably exceeds the covenant of 1.33x.", True),
    ("TOL/TNW of 3.20x remains within the 3.00x ceiling.", True),
    ("The current ratio of 1.05x is below the 1.33x benchmark.", False),
    ("Debt/EBITDA of 2.52x and TOL/TNW of 0.86x are within limits of 3.50x and 3.00x respectively.", False),
    ("DSCR of 2.59x is resilient, dropping no lower than 2.40x under stress.", False),
    ("DSCR of 2.90x does not fall below 1.25x.", False),
    ("Interest coverage of 10.81x in FY26 stays resilient even under a +200 bps test at 9.85x.", False),
])
def test_threshold_arithmetic(tight, text, bad):
    assert bool([c for c in _say(text, tight) if c[0] == "table"]) is bad


def _stress(ctx):
    return {s["scenario"]: s["dscr"] for s in ctx["cma"]["sensitivity"]}


def test_stress_case_must_quote_its_own_row():
    ctx = _table_ctx()
    s = _stress(ctx)
    both, rate, worst = s["Sales -10% and margin -2 pp"], s["Interest rate +200 bps"], min(s.values())
    assert len({both, rate, worst}) == 3
    got = _say(f"DSCR stays at {rate:.2f}x under combined sales -10% and margin -2 pp.", ctx)
    assert got == [("table", f"{rate:.2f}x is the DSCR for interest rate +200 bps; sales -10% and margin -2 pp gives {both:.2f}x")]
    assert _say(f"Under a 10% decline in sales and a 2 percentage point margin contraction the DSCR is {both:.2f}x.", ctx) == []
    assert _say(f"A 200 bps rate rise gives a DSCR of {rate:.2f}x.", ctx) == []
    got = _say(f"Even in the most severe combined scenario of a 10% sales decline and a 2 pp margin contraction, the DSCR is {both:.2f}x.", ctx)
    assert len(got) == 1 and f"{worst:.2f}x" in got[0][1]


def test_ratio_quoted_for_the_wrong_year():
    ctx = _ctx()
    by = {claims._year(a["year"]): a["debt_ebitda"] for a in ctx["cma"]["actuals"]}
    assert by[25] != by[26]
    assert _say(f"Total debt/EBITDA stood at {by[25]:.2f}x in FY26.", ctx) == [
        ("table", f"{by[25]:.2f}x is total debt/EBITDA for FY25; FY26 is {by[26]:.2f}x")]
    assert _say(f"Total debt/EBITDA moved from {by[25]:.2f}x in FY25 to {by[26]:.2f}x in FY26.", ctx) == []
    assert _say(f"Total debt/EBITDA is low and total debt/TNW was {by[25]:.2f}x in FY26.", ctx) == []


# ── units and the loan amount ────────────────────────────────────────────────

def _loan(cr):
    return cam_v2.build_ctx({"deep": {}, "facility": {"type": "term_loan", "amount_inr": cr * 1e7}}, "Co", "", {}, {}, {})


@pytest.mark.parametrize("text,cr,bad", [
    ("It is proposed to extend a term loan facility of ₹1,00,000 Cr.", 1, True),
    ("The proposed term loan of ₹25 Cr is for capex.", 250, True),
    ("The proposed term loan of ₹250.00 Cr is for capex.", 250, False),
    ("The proposed term loan of ₹50 lakh is for capex.", 0.5, False),
    ("The proposed facility takes total debt to ₹675 Cr.", 1, False),
    ("It is proposed to renew existing limits of ₹400 Cr.", 250, False),
    ("The proposed term loan is repaid ₹50 Cr per annum.", 250, False),
])
def test_loan_amount_matches_the_case_even_without_accounts(text, cr, bad):
    assert bool(_say(text, _loan(cr), "proposed_structure")) is bad


def test_two_amounts_for_one_figure_and_garbled_units():
    ctx = _loan(1)
    assert _say("Exposure is ₹1,000 Cr (equivalent to ₹100 Cr).", ctx)[0][0] == "amount"
    assert _say("A fine of ₹50 lakh (₹0.5 Cr) was paid.", ctx) == []
    assert _say("The Budget set aside ₹0.12 Cr crore for capex.", ctx)[0][0] == "amount"


def test_lakh_crore_is_not_converted():
    assert cam_v2.to_crore_text("the ₹111 lakh crore pipeline") == "the ₹111 lakh crore pipeline"
    assert cam_v2.to_crore_text("₹4,500 lakhs") == "₹45.0 Cr"


def _generate(say, fac=FAC, deep=None):
    def llm(p):
        out = _fake_llm(p)
        for k, v in say.items():
            out = out.replace(f"Commentary for {k}.", v)
        return out
    return cam_v2.generate({"deep": deep or copy.deepcopy(DEEP), "facility": fac}, "Co", "", {}, {}, {}, llm=llm)


def test_loan_written_in_lakhs_is_caught_as_it_appears_in_the_memo():
    """Lakhs were converted after the checks ran, so this amount was never tested."""
    out = _generate({"proposed_structure": "The proposed term loan of ₹1,00,00,000 Lakhs is for capex."})
    got = out["_summary"]["figure_check"]["claims"]
    assert [c["kind"] for c in got] == ["amount"] and got[0]["excerpt"] in out["proposed_structure"]["content"].replace("**", "")


def test_yearly_repayment_and_quarter_margin_are_not_false_alarms():
    d = copy.deepcopy(DEEP)
    d["rows"]["lt_borrowings"] = [None, 120, 94, 232, 495]  # with leases, ₹101 Cr a year over 5 years
    fac = {"type": "term_loan", "amount_inr": 1e7}
    a = cma.build(d, fac)["projections"]["assumptions"]["existing_principal_pa_cr"]
    assert a == 101.0
    out = _generate({"leverage_debt": f"Accruals give a buffer against annual term repayments of ₹{a:,.1f} Cr plus proposed facility obligations.",
                     "interim_performance": "EBITDA for Jun 2026 came with an EBITDA margin of 3.0%."}, fac, d)
    fc = out["_summary"]["figure_check"]
    assert not [u for u in fc["untraced"] if u["section"] == "leverage_debt" and "₹" in u["figure"]]
    assert not [m for m in fc["mismatched"] if m["ratio"] == "EBITDA MARGIN"]


def test_a_list_of_stress_cases_that_ends_with_the_combined_one():
    """Live Bharat Forge redraft: naming the combined case hid the single ones, so correct figures were reported."""
    ctx = _table_ctx()
    by = {r["scenario"]: r["dscr"] for r in ctx["cma"]["sensitivity"]}
    s10, m2, bps, both = (by[k] for k in ("Sales -10%", "EBITDA margin -2 pp", "Interest rate +200 bps", "Sales -10% and margin -2 pp"))
    text = (f"DSCR stays above 1.25x, registering {s10:.2f}x under a 10% sales decline, {m2:.2f}x under a 2 percentage point margin contraction, "
            f"{bps:.2f}x under a 200 bps rate hike, and {both:.2f}x under combined sales and margin stress.")
    assert not [c for c in _say(text, ctx) if "is the DSCR for" in c[1]]
    assert [c for c in _say(f"DSCR falls from {by['Base case']:.2f}x to {s10:.2f}x under a combined 10% sales decline and 2 pp margin contraction.", ctx)
            if "is the DSCR for" in c[1]]


def test_two_starting_amounts_are_not_a_growth_pair():
    assert run("PAT was a loss of ₹90 Cr, down 131.7% YoY from a profit of ₹284 Cr in Jun 2025 and dropping 138.6% sequentially from ₹233 Cr in Mar 2026.", "interim_performance") == []
    assert run("Debt moved from ₹100 Cr to ₹150 Cr, up 90% from ₹100 Cr.")


def test_stress_sizes_written_with_a_decimal():
    """Live HUL redraft: "15.0%" was not read as 15%, so correct figures were reported."""
    ctx = _table_ctx()
    s = _stress(ctx)
    text = (f"Under a sales drop of 15.0%, the DSCR declines to {s['Sales -15%']:.2f}x, while an EBITDA margin contraction of 5 percentage points lowers the DSCR to {s['EBITDA margin -5 pp']:.2f}x. "
            f"A rate hike of 200 bps yields a DSCR of {s['Interest rate +200 bps']:.2f}x, and the combined stress of a 10.0% sales drop and 2.0 percentage point margin contraction results in a DSCR of {s['Sales -10% and margin -2 pp']:.2f}x.")
    assert _say(text, ctx, "facility_assessment") == []


def test_reported_figure_given_to_a_later_year():
    """Live Krsnaa redraft: "₹87.0 Cr in FY27" was FY25's operating cash flow; live HUL called FY26's "projected"."""
    ctx = _table_ctx(operating_cf=[128, 76, 24, 87, 143])
    f = claims.Facts(ctx)
    last, v, was = f.years[-1], f.get(f.main, "cfo", f.years[-1]), f.get(f.main, "cfo", f.years[-2])
    assert v and was and v != was
    got = _say(f"Operating cash flows were ₹{was:,.1f} Cr in FY{last + 1} and ₹{v:,.1f} Cr in FY{last}.", ctx)
    assert got == [("growth", f"{claims._amt(was)} is operating cash flow for FY{last - 1}; FY{last + 1} is not reported yet")]
    assert [k for k, _ in _say(f"It is backed by a projected operating cash flow of ₹{v:,.1f} Cr in FY{last}.", ctx)] == ["growth"]
    assert _say(f"Operating cash flow was ₹{was:,.1f} Cr in FY{last - 1} and ₹{v:,.1f} Cr in FY{last}.", ctx) == []


def test_amount_given_to_the_wrong_quarter():
    """Live HUL: December's ₹4,048 Cr of other income was placed in March 2026."""
    ctx = _table_ctx()
    ctx["deep"]["quarters"] = {"periods": ["Dec 2025", "Mar 2026", "Jun 2026"],
                               "rows": {"sales": [16441, 16351, 17341], "other_income": [4048, 503, 113], "pat": [6603, 2994, 2680]}}
    assert _say("Other income was ₹4,048 Cr in March 2026.", ctx, "interim_performance") == [("growth", "₹4,048 Cr is a Dec 2025 figure, not Mar 2026")]
    for ok in ("Other income was ₹4,048 Cr in Dec 2025 and ₹503 Cr in Mar 2026.", "PAT of ₹2,680 Cr compares with ₹2,994 Cr in Mar 2026.",
               "Segment revenue was ₹5,100 Cr in Mar 2026."):
        assert _say(ok, ctx, "interim_performance") == []


def test_tenor_and_tight_current_ratio():
    """Live Krsnaa: a 12-month facility given a 10-month tenor, and 2.51x called tight."""
    ctx = _table_ctx()
    ctx["cma"]["facility"] = {**ctx["cma"]["facility"], "is_wc": True}
    ctx["ratios"] = {**ctx["ratios"], "current_ratio": 2.51}
    assert _say("The facility has a 10-month tenor.", ctx) == [("table", "The facility table shows 12 months, not 10 months")]
    assert _say("The facility has a 12-month tenor.", ctx) == [] == _say("It carries a 1-year tenor.", ctx)
    assert _say("Maintains a tight current ratio of 2.51x.", ctx) == [("table", "The current ratio of 2.51x is above the 1.33x norm, not tight")]
    ctx["ratios"]["current_ratio"] = 0.58
    assert _say("The tight current ratio of 0.58x is structural.", ctx) == []
    ctx["cma"]["facility"] = {**ctx["cma"]["facility"], "is_wc": False, "tenor_years": 5}
    assert _say("An indicative tenor of 5 years applies.", ctx) == []
    assert _say("An indicative tenor of 7 years applies.", ctx) == [("table", "The facility table shows 5 years, not 7 years")]


def test_growth_that_only_equals_the_median():
    """Live HUL: "9.8% YoY ... outpaces the peer median of 9.8%"."""
    ctx = _table_ctx()
    assert [i for _k, i in _say("On a standalone basis growth of 9.8% YoY in the latest quarter outpaces the peer median of 9.8%.", ctx, "peer_comparison")] == ["9.8% only equals the median of 9.8%"]
    assert _say("On a standalone basis growth of 9.8% outpaces the peer median of 7.1%.", ctx, "peer_comparison") == []


def test_the_combined_stress_named_without_its_numbers():
    """Live Krsnaa: a correct list was reported because "a combined sales and margin drop" carries no percentages."""
    ctx = _table_ctx()
    s = _stress(ctx)
    m5, s15, both = s["EBITDA margin -5 pp"], s["Sales -15%"], s["Sales -10% and margin -2 pp"]
    for last in ("a combined sales and margin drop", "combined sales and margin shocks"):
        assert _say(f"DSCR falls to {m5:.2f}x under a -5 pp EBITDA margin drop, {both:.2f}x under {last}, and {s15:.2f}x under a -15% sales drop.", ctx) == []
    assert [k for k, _ in _say(f"DSCR falls to {both:.2f}x under a -5 pp EBITDA margin drop.", ctx)] == ["table"]


def test_a_projection_beside_the_actual_figure():
    """Live Krsnaa: "₹1,102 Cr (projected for FY28E) or ₹980 Cr (FY26 actual)" is right; only the first is a projection."""
    ctx = _table_ctx()
    f = claims.Facts(ctx)
    last = f.years[-1]
    v = f.get(f.main, "net_worth", last)
    assert v and _say(f"Size relative to the net worth of ₹{v * 1.3:,.0f} Cr (projected for FY{last + 2}E) or ₹{v:,.0f} Cr (FY{last} actual) needs checking.", ctx) == []
    assert [k for k, _ in _say(f"The projected net worth of ₹{v:,.0f} Cr in FY{last} is adequate.", ctx)] == ["growth"]
