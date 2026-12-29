"""Defects found by running 20 listed companies through the portal (2026-12-27)."""
import httpx
import pytest
from bs4 import BeautifulSoup

import cam_v2
import cma
import researcher
import screener_deep as sd
from tests.test_trust_pass import DEEP, FAC, _deep


def _tbl(sec, heads, rows):
    h = "".join(f"<th>{x}</th>" for x in [""] + heads)
    b = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in [k] + v) + "</tr>" for k, v in rows.items())
    return f'<section id="{sec}"><table><tr>{h}</tr>{b}</table></section>'


def _page(heads, pl, bs, extra=""):
    return BeautifulSoup("<h1>X Ltd</h1>" + extra + _tbl("profit-loss", heads, pl) + _tbl("balance-sheet", heads, bs), "lxml")


BANK_PL = {"Revenue": ["100", "120"], "Interest": ["40", "50"], "Expenses": ["30", "35"], "Financing Profit": ["30", "35"],
           "Net Profit": ["22", "26"], "Depreciation": ["1", "1"]}
NBFC_BS = {"Equity Capital": ["10", "10"], "Reserves": ["90", "110"], "Borrowing": ["500", "600"], "Total Assets": ["620", "740"],
           "Other Liabilities": ["20", "20"], "Total Liabilities": ["620", "740"]}
IND = '<a title="Broad Industry" href="/market/x/">{}</a><a title="Industry" href="/market/x/y/">{}</a>'


def _lender(kind="Finance", ind="Non Banking Financial Company (NBFC)", bs=NBFC_BS):
    d = sd.build_spread(_page(["Mar 2025", "Mar 2026"], BANK_PL, bs, IND.format(kind, ind)), {}, "Consolidated")
    return {**d, "url": "https://www.screener.in/company/X/"}


def _ctx(deep, **kw):
    return cam_v2.build_ctx({"deep": deep, "facility": FAC, "company_info": {"listed_name": "X Ltd"}}, "X Ltd", "", {}, {}, {}, **kw)


# ── source reliability ───────────────────────────────────────────────────────

class _R:
    def __init__(self, code, text="", js=None):
        self.status_code, self.text, self._js, self.headers, self.url = code, text, js or {}, {}, "https://www.screener.in/company/X/"

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("x", request=None, response=self)


def test_rate_limited_schedule_is_retried_then_fails_loudly(monkeypatch):
    import screener_http
    monkeypatch.setattr(screener_http.time, "sleep", lambda s: None)
    replies = [_R(429), _R(200, js={"Long term Borrowings": {"Mar 2026": "5"}})]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: replies.pop(0) if replies else _R(200))
    assert sd.fetch_schedules("1", True)["Borrowings"]
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _R(429))
    with pytest.raises(screener_http.SourceBusy):
        sd.fetch_schedules("1", True)


def test_no_silent_switch_to_standalone_accounts(monkeypatch):
    """Vedanta was spread on standalone sales of 24,252 instead of 78,437."""
    import screener_http
    monkeypatch.setattr(screener_http.time, "sleep", lambda s: None)
    monkeypatch.setattr(httpx, "get", lambda url, **k: _R(429 if "consolidated" in url else 200, "<html></html>"))
    with pytest.raises(screener_http.SourceBusy):
        sd.fetch_deep("VEDL", "<html>Standalone Figures</html>")


def test_unknown_debt_split_is_not_read_as_no_repayments():
    """Adani Power: 54,670 Cr of debt, split unavailable, DSCR projected at 770x."""
    n = [None] * 5
    deep = _deep(lt_borrowings=n, st_borrowings=n, lease_liabilities=n, borrowings=[100, 100, 100, 100, 100],
                 inventories=n, receivables=n, cash=n, loans_advances=n, other_asset_items=n)
    cm = cma.build(deep, FAC)
    assert cm["actuals"][-1]["term_debt"] == 100
    assert cm["projections"]["rows"][1]["principal_existing"] == 20
    assert cm["assessment"]["liquidity"]["rating"] == "Not available" and "0.00x" not in cm["assessment"]["liquidity"]["basis"]


# ── year-ends ────────────────────────────────────────────────────────────────

CO_PL = {"Sales": ["100", "150"], "Operating Profit": ["20", "30"], "Net Profit": ["10", "15"]}
CO_BS = {"Equity Capital": ["10", "10"], "Reserves": ["40", "50"], "Total Assets": ["90", "100"], "Borrowings": ["5", "6"]}


def test_december_year_end_is_read():
    d = sd.build_spread(_page(["Dec 2024", "Dec 2025"], CO_PL, CO_BS), {}, "Standalone")
    assert d["years"] == ["Dec 2024", "Dec 2025"] and d["rows"]["sales"] == [100, 150]


@pytest.mark.parametrize("heads,months,sales", [(["Sep 2024", "Mar 2026 18m"], 18, 100), (["Jun 2024", "Mar 2025"], 9, 200)])
def test_long_and_short_periods_are_annualised_and_disclosed(heads, months, sales):
    d = sd.build_spread(_page(heads, CO_PL, CO_BS), {}, "Standalone")
    last = d["years"][-1]
    assert d["period_months"] == {last: months} and d["rows"]["sales"][-1] == sales
    assert d["rows"]["borrowings"][-1] == 6  # a balance, not a flow
    assert f"{months} months" in cam_v2.assumptions_md(_ctx(d))


def test_accounts_are_not_joined_across_a_gap():
    heads = ["Dec 2011", "Dec 2012", "Dec 2024", "Dec 2025"]
    d = sd.build_spread(_page(heads, {k: v * 2 for k, v in CO_PL.items()}, {k: v * 2 for k, v in CO_BS.items()}), {}, "Consolidated")
    assert d["years"] == ["Dec 2024", "Dec 2025"]


def test_empty_or_stale_consolidated_page_gives_way_to_standalone():
    three = ["Mar 2024", "Mar 2025", "Mar 2026"]
    alone = _page(three, {k: v + ["9"] for k, v in CO_PL.items()}, {k: v + ["9"] for k, v in CO_BS.items()})
    assert not sd._usable_consolidated(_page([], CO_PL, CO_BS), alone)
    assert not sd._usable_consolidated(_page(["Mar 2012", "Mar 2013"], CO_PL, CO_BS), alone)
    assert sd._usable_consolidated(alone, alone)


def test_missing_cash_flow_year_is_not_negative():
    liq = cma.build(_deep(cfo=[90, 90, None, 90, 90]), FAC)["assessment"]["liquidity"]
    assert "negative" not in liq["basis"].lower().replace("negative cash-conversion", "")


def test_public_data_reads_other_year_ends_and_lender_revenue():
    import public_data
    assert public_data._annual_keys({"Dec 2024": "1", "Dec 2025": "2", "TTM": "3"}, 3) == ["Dec 2024", "Dec 2025"]


# ── lenders ──────────────────────────────────────────────────────────────────

def test_lender_debt_and_metrics():
    d = _lender()
    assert d["fi"] == "nbfc" and d["rows"]["borrowings"] == [500, 600]
    a = cma.build(d, FAC)["actuals"][-1]
    assert a["total_debt"] == 600 and a["gearing"] == 5.0 and a["nii"] == 70 and a["roa"] == pytest.approx(3.8, abs=0.1)
    assert a["dscr"] is None and a["ebitda_margin"] is None and a["fcf"] is None


@pytest.mark.parametrize("kind,ind,bs,fi", [
    ("Banks", "Private Sector Bank", {**NBFC_BS, "Deposits": ["1", "1"]}, "bank"), ("Insurance", "Life Insurance", CO_BS, "insurer")])
def test_banks_and_insurers_are_recognised(kind, ind, bs, fi):
    assert _lender(kind, ind, bs)["fi"] == fi


def test_lender_memo_never_uses_corporate_measures():
    """Bajaj Finance was given nil debt and a DSCR of 60x rising to 117x, listed as a strength."""
    c = _ctx(_lender())
    assert c["decision"]["stance"] == "refer" and "lender" in " ".join(c["decision"]["reasons"]).lower()
    assert c["scorecard"]["rated"] is False
    out = "\n".join(cam_v2.compose(c, {}).values())
    assert "CRAR" in out and "₹Nil" not in out
    for bad in ("Pro forma DSCR", "MPBF", "EBITDA margin", "Sensitivity analysis", "Current ratio"):
        assert bad not in out, bad
    assert "never" in cam_v2.fi_rules(c).lower()
    assert any("CRAR" in i for _p, i, _w in cam_v2.info_requests(c))
    assert cam_v2.summary(c)["fi"]["kind"] == "nbfc"


def test_old_lender_case_without_borrowings_is_not_supported():
    rows = {**DEEP["rows"], "ebitda": [None] * 5, "borrowings": [None] * 5, "interest": [10] * 5}
    c = _ctx({**DEEP, "rows": rows})
    assert c["cma"].get("fi") and c["decision"]["stance"] == "refer"


# ── judgement ────────────────────────────────────────────────────────────────

def test_cash_rich_borrower_is_referred_not_rejected():
    weak = dict(ebitda=[9, 9, 9, 9, 9], pat=[1, 1, 1, 1, 1], pbt=[1, 1, 1, 1, 1])
    assert _ctx(_deep(**weak))["decision"]["stance"] == "not_supported"
    d = _ctx(_deep(**weak, investments=[5000] * 5))["decision"]
    assert d["stance"] == "refer" and any("exceed" in r and "DSCR" in r for r in d["reasons"])


# ── research ─────────────────────────────────────────────────────────────────

def test_research_uses_current_years_and_plain_queries(monkeypatch):
    from datetime import date
    seen, prompts = [], []

    def llm(p):
        prompts.append(p)
        if "QUERIES:" in p:
            return 'SUMMARY: x\nGAPS:\n1. a\nQUERIES:\n1. "X Ltd credit rating CRISIL"\n2. "X Ltd" litigation NCLT\nSCORES:\nfinancials: 40'
        return "W" * 9000 if "encyclopaedia" in p else "brief"
    monkeypatch.setattr(researcher, "_llm_call", llm)
    monkeypatch.setattr(researcher, "_ddg_search", lambda q, **k: seen.append(q) or [{"title": "t", "url": "u", "snippet": "WEBFACT"}])
    monkeypatch.setattr(researcher, "_fetch_page", lambda u: "")
    out = researcher.run_research("X Ltd", "Steel")
    assert out["brief"] == "brief"
    assert str(date.today().year) in seen[0] and not any('"' in q for q in seen)
    assert "X Ltd litigation NCLT" in seen
    assert "WEBFACT" in prompts[-1] and any("WEBFACT" in p for p in prompts if "QUERIES:" in p)
    assert "2023–2025" not in prompts[-1]


def test_no_web_results_is_not_reported_as_research(monkeypatch):
    monkeypatch.setattr(researcher, "_llm_call", lambda p: "from memory")
    monkeypatch.setattr(researcher, "_ddg_search", lambda q, **k: [])
    assert researcher.run_research("X Ltd", "Steel")["brief"] == ""


def test_memo_sees_the_whole_research_brief():
    c = cam_v2.build_ctx({"deep": DEEP, "facility": FAC, "company_info": {}}, "Co", "x" * 8000 + "ICRA DOWNGRADE", {}, {}, {})
    assert "ICRA DOWNGRADE" in cam_v2.build_context(c)


def test_overloaded_gemini_model_is_skipped_next_time(monkeypatch):
    import sys
    import types

    import llm_providers as lp
    calls = []

    class Client:
        def __init__(self, **k):
            self.models = self

        def generate_content(self, model, contents):
            calls.append(model)
            if model == "a":
                raise RuntimeError("503 UNAVAILABLE")
            return types.SimpleNamespace(text="ok")
    genai = types.SimpleNamespace(Client=Client, types=types.SimpleNamespace(HttpOptions=lambda **k: None))
    monkeypatch.setitem(sys.modules, "google", types.SimpleNamespace(genai=genai))
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setattr(lp, "GEMINI_MODELS", ["a", "b"])
    monkeypatch.setattr(lp, "_benched", {})
    assert lp.gemini_text("p", 1) == lp.gemini_text("p", 1) == "ok"
    assert calls == ["a", "b", "b"]


# ── second round, from reading the memos ─────────────────────────────────────

def test_rs_dot_amounts_are_traced():
    import grounding
    assert not grounding.check({"a": "Contingent liabilities of ₹35,00,416 Cr."}, "✗ Contingent liabilities of Rs.35,00,416 Cr.")["untraced"]


def test_small_fines_stay_in_lakh():
    assert cam_v2.to_crore_text("a fine of ₹3.75 lakh") == "a fine of ₹3.75 lakh"
    assert "₹2.5 Cr" in cam_v2.to_crore_text("₹250 lakh")


def test_growth_rates_are_supplied_not_left_to_the_model():
    lines = cam_v2.change_lines(_ctx(DEEP))
    s = DEEP["rows"]["sales"]
    assert f"sales {(s[-1] / s[-2] - 1) * 100:.1f}%" in lines


def test_insurer_wording():
    c = _ctx(_lender("Insurance", "Life Insurance", CO_BS))
    out = "\n".join(cam_v2.compose(c, {}).values())
    assert "a insurance" not in out and "Interest is its main" not in out
