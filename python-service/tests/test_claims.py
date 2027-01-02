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
