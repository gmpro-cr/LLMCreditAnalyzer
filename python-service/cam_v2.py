"""Detailed CAM (v2): deterministic tables + analytical commentary per section.

Used when the case has the deep spread (financials["deep"], from screener_deep).
Every number in a table comes from cma.py / the annual-report analysis / the RM's
inputs; the LLM writes commentary that must cite those figures. Anything not
available publicly is shown as "[RM to provide: ...]" and collected in the
"Information Required from RM" section, so the RM can fill it in the Data Room
and regenerate.

Section keys are the UI keys (memo_sections.section_key) directly.
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Any, Dict, List, Optional, Tuple, Union

import cma as cma_mod
import decision as decision_mod
import claims
import grounding
import organogram as og
from annual_report import renormalise
from cam_tables import COVENANTS, _inr, peer_table
from credit_score import apply_caps, compute_scorecard, format_scorecard_md
from ews_checklist import format_ews_checklist_md
from finance_utils import EXISTING_DEBT_AMORT_YEARS, as_number
from identity import source_entity
from risk_flags import generate_risk_flags, trend_flags
from validators import audit_facility_amounts, audit_memo_figures, strip_rupee_restatements

logger = logging.getLogger(__name__)

RM = "[RM to provide]"

# (key, title, drafted by LLM)
SECTIONS: List[Tuple[str, str, bool]] = [
    ("executive_summary", "Executive Summary", True),
    ("proposed_structure", "Proposal & Facility Structure", True),
    ("business_profile", "Company & Business Profile", True),
    ("group_organogram", "Group Structure", True),
    ("promoter_background", "Shareholding, Board & Management", True),
    ("industry_analysis", "Industry Outlook", True),
    ("financial_analysis", "Financial Analysis — Summary", True),
    ("sales_profitability", "Revenue & Profitability", True),
    ("leverage_debt", "Leverage, Debt Profile & Debt Servicing", True),
    ("working_capital_analysis", "Liquidity & Working Capital", True),
    ("interim_performance", "Interim Performance", True),
    ("facility_assessment", "Assessment of Facilities & Sensitivity", True),
    ("banking_arrangement", "Banking Arrangement & Credit Ratings", True),
    ("contingent_rpt", "Contingent Liabilities, Related Parties & Audit", True),
    ("peer_comparison", "Peer Comparison", True),
    ("due_diligence", "Due Diligence & Hygiene Checks", True),
    ("risk_summary", "Key Risks & Mitigants", True),
    ("recommendation", "Recommendation, Terms & Covenants", True),
    ("ews_checklist", "EWS Checklist", False),
    ("reference_check", "Reference Check", False),
    ("information_required", "Information Required from RM", False),
]
TITLES = {k: t for k, t, _ in SECTIONS}

CONFIDENCE = {
    "executive_summary": ("medium", "Synthesised from all sections; review each source section"),
    "proposed_structure": ("low", "Facility terms need RM confirmation"),
    "business_profile": ("medium", "Annual report + Screener; customers/suppliers need RM input"),
    "group_organogram": ("medium", "Annual report Form AOC-1; RM to verify the structure"),
    "promoter_background": ("medium", "Shareholding (Screener) and board (annual report); KYC by RM"),
    "industry_analysis": ("medium", "Annual report MD&A and web research"),
    "financial_analysis": ("high", "Computed from Screener statements; verify against audited accounts"),
    "sales_profitability": ("high", "Computed from Screener statements"),
    "leverage_debt": ("medium", "Debt split from Screener schedules; repayment schedule from RM"),
    "working_capital_analysis": ("medium", "Current assets/liabilities on Screener classification (approx.)"),
    "interim_performance": ("high", "Screener quarterly results"),
    "facility_assessment": ("medium", "Indicative projections; tenor/terms from RM"),
    "banking_arrangement": ("low", "Ratings from annual report; lender-wise details from RM"),
    "contingent_rpt": ("medium", "Annual report notes"),
    "peer_comparison": ("medium", "Screener peer data (latest quarter)"),
    "due_diligence": ("low", "Public checks done; bureau/regulatory checks pending with RM"),
    "risk_summary": ("medium", "Synthesised; RM judgement required"),
    "recommendation": ("low", "Stance derived from the figures; the RM and credit officer decide"),
    "ews_checklist": ("low", "Standard EWS parameters — monitor post-sanction"),
    "reference_check": ("low", "RM to complete"),
    "information_required": ("high", "Generated from data gaps"),
}


# ── formatting ───────────────────────────────────────────────────────────────

def fa(v) -> str:
    """₹ crore amount: Indian grouping, whole crore from 100, one decimal below."""
    n = as_number(v)
    if n is None:
        return "—"
    if n == 0:
        return "Nil"
    if abs(n) >= 100:
        return _inr(n)
    return f"{n:,.1f}" if abs(n) >= 1 or n == 0 else f"{n:,.2f}"


def fx(v) -> str:
    n = as_number(v)
    return "—" if n is None else f"{n:.2f}x"


def fp(v, d: int = 1) -> str:
    n = as_number(v)
    return "—" if n is None else f"{n:.{d}f}%"


def fd(v) -> str:
    n = as_number(v)
    return "—" if n is None else f"{n:.0f}"


_MILLION = re.compile(r"(?:₹|Rs\.?|INR)\s?([\d,]+(?:\.\d+)?)\s*(million|mn|lakhs?)\b(?!\s*(?:crores?|cr)\b)", re.I)


def to_crore_text(text: str) -> str:
    """'₹40,080 million' -> '₹4,008 Cr' (annual-report notes are often in ₹ million or lakh)."""
    def sub(m):
        v = as_number(m.group(1))
        if v is None:
            return m.group(0)
        if m.group(2).lower().startswith("lakh") and v < 100:
            return m.group(0)  # a ₹3.75 lakh fine is not "₹0.04 Cr"
        cr = v / 10 if m.group(2).lower() in ("million", "mn") else v / 100
        return f"₹{fa(cr)} Cr"
    return _MILLION.sub(sub, text or "")


_ASSURANCES = re.compile(
    r"\b(unblemished|impeccable|spotless|clean|satisfactory|regular|healthy|sound)\s+"
    r"(banking|account|repayment|credit)\s+(conduct|track[- ]record|history|record)", re.I)


def scrub_assurances(text: str, rm_has_conduct: bool) -> str:
    """Account-conduct claims need the RM's evidence; without it, replace them."""
    if rm_has_conduct:
        return text
    return _ASSURANCES.sub("account conduct [RM to provide: account conduct]", text or "")


_NUMBER_CELL = re.compile(r"^[<>≥≤]?=?\s*[-+(]*\s*(?:₹|Rs\.?)?\s*[-+]?[\d,]+(?:\.\d+)?\s*(?:x|%|Cr)?\)?$")


def is_number_column(cells: List[Any]) -> bool:
    """True when at least half of the filled cells are numbers. Dashes say nothing about a column."""
    filled = [c for c in (str(v if v is not None else "").replace("*", "").strip() for v in cells) if c not in ("", "—", "–", "-")]
    return not filled or 2 * sum(bool(_NUMBER_CELL.match(c)) for c in filled) >= len(filled)


def clip(text: Any, limit: int) -> str:
    """Tidy extracted text for a table cell; if it is too long, end on a whole word with an ellipsis."""
    t = re.sub(r"^[-–•]\s+", "", " ".join(str(text or "").split()))
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-–") + "…"
    return t or "—"


def table(head: List[str], rows: List[List[str]], align_right_from: int = 1) -> str:
    """Markdown table. From align_right_from on, columns that hold numbers are right-aligned."""
    if not rows:
        return ""
    cells = [["—" if c in (None, "") else " ".join(str(c).replace("|", "/").split()) for c in r] for r in rows]
    right = [i >= align_right_from and is_number_column([r[i] for r in cells if i < len(r)]) for i in range(len(head))]
    sep = "|" + "|".join("---:" if x else "---" for x in right) + "|"
    return "\n".join(["| " + " | ".join(head) + " |", sep] + ["| " + " | ".join(r) + " |" for r in cells])


def bullets(items: List[str]) -> str:
    return "\n".join(f"- {i}" for i in items if i)


def src(text: str) -> str:
    return f"_Source: {text}_"


# ── data access helpers ──────────────────────────────────────────────────────

def _ar_topic(ar: Dict[str, Any], topic: str) -> Dict[str, Any]:
    return ((ar or {}).get("topics") or {}).get(topic) or {}


def _rm(rm: Dict[str, Any], *path, default=None):
    cur: Any = rm or {}
    for p in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(p)
    return cur if cur not in (None, "", []) else default


def _years(cm: Dict[str, Any]) -> List[Dict[str, Any]]:
    return (cm.get("actuals") or []) + ((cm.get("projections") or {}).get("rows") or [])


def _fy(label: str) -> str:
    m = re.search(r"(\d{4})", str(label))
    if not m:
        return str(label)
    return f"FY{m.group(1)[2:]}" + ("E" if str(label).endswith("E") else "")


# ── deterministic section parts ──────────────────────────────────────────────

def rating_summary(ar: Dict[str, Any]) -> str:
    """'ICRA: AA+ (Stable) / A1+; CARE: AA+ (Stable) / A1+' from the extracted rating rows."""
    by: Dict[str, Dict[str, set]] = {}
    for r in _ar_topic(ar, "ratings").get("ratings") or []:
        agency, raw = (r.get("agency") or "").strip(), str(r.get("rating") or "")
        if not agency or not raw or "withdrawn" in str(r.get("action") or "").lower():
            continue
        d = by.setdefault(agency.upper(), {"lt": set(), "st": set(), "outlook": set()})
        for g in re.findall(r"(A1\+?|A[1-4]\+?|AAA|AA[+-]?|A[+-]?|BBB[+-]?|BB[+-]?|B[+-]?|C|D)(?![A-Za-z0-9])",
                            re.sub(r"\[?(ICRA|CARE|CRISIL|IND|Brickwork|Acuite)\]?", " ", raw, flags=re.I)):
            (d["st"] if re.match(r"A[1-4]", g) else d["lt"]).add(g)
        if r.get("outlook"):
            d["outlook"].add(str(r["outlook"]).title())
    order = ["AAA", "AA+", "AA", "AA-", "A+", "A", "A-", "BBB+", "BBB", "BBB-"]
    parts = []
    for ag, d in by.items():
        lt = sorted(d["lt"], key=lambda g: order.index(g) if g in order else 99)
        txt = (lt[0] if lt else "") + (f" ({'/'.join(sorted(d['outlook']))})" if lt and d["outlook"] else "")
        if d["st"]:
            txt += (" / " if txt else "") + sorted(d["st"])[0]
        if txt:
            parts.append(f"{ag}: {txt}")
    return "; ".join(parts)


def rating_hint(ctx: Dict[str, Any]) -> str:
    """'latest rating action listed: ICRA, 29 Jun' — Screener lists rating actions by
    agency and date without the grade, so the RM knows a rationale exists to obtain."""
    for line in (ctx["fin"].get("company_info") or {}).get("credit_ratings") or []:
        m = re.search(r"Rating update \| (\d{1,2} [A-Z][a-z]{2}(?: \d{4})?) from ([A-Za-z]+)", str(line))
        if m:
            return f"latest rating action listed: {m.group(2).upper()}, {m.group(1)}"
    return ""


def entity_label(ent: Dict[str, Any]) -> str:
    name = ent.get("listed_name") or "not recorded — re-fetch the financials to confirm"
    tick = f" ({ent['ticker']})" if ent.get("ticker") else ""
    note = {"mismatch": " — **NOT THE BORROWER**", "partial": " — name differs from the borrower; RM to confirm"}
    return name + tick + note.get(ent.get("status"), "")


def snapshot_table(ctx: Dict[str, Any]) -> str:
    cm, fac = ctx["cma"], ctx["cma"]["facility"]
    a = (cm.get("actuals") or [{}])[-1]
    ext = rating_summary(ctx["ar"]) or (f"{RM} — {rating_hint(ctx)}" if rating_hint(ctx) else RM)
    ent = ctx["entity"]
    if cm.get("fi"):
        q = cm.get("fi_quality") or {}
        figures = [[f"Income ({_fy(a.get('year'))}, {cm['basis'].lower()}) / PAT", f"₹{fa(a.get('sales'))} Cr / ₹{fa(a.get('pat'))} Cr"],
                   ["Net worth / Borrowings", f"₹{fa(a.get('net_worth'))} Cr / " + (f"₹{fa(a['total_debt'])} Cr" if a.get("total_debt") is not None else "not available")],
                   ["ROA · ROE", f"{fp(a.get('roa'))} · {fp(a.get('roe'))}"]]
        if cm["fi"] != "insurer":
            figures += [["(Borrowings + deposits) / net worth", fx(a.get("gearing"))],
                        ["Gross / Net NPA", f"{fp(q.get('gnpa'), 2)} / {fp(q.get('nnpa'), 2)} ({q['as_of']})" if q else RM]]
    else:
        figures = None
    rows = [
        ["Borrower", ctx["company"]],
        ["Financial statements of", entity_label(ent)],
        ["Sector", ctx.get("sector") or "—"],
        ["Proposed facility", f"{fac['type'].replace('_', ' ').title()} — ₹{fac['amount_cr']:,.2f} Cr"],
        ["External rating", ext],
        ["Internal rating (model)", ctx.get("grade") or "—"],
        *(figures if figures is not None else [
        [f"Revenue ({_fy(a.get('year'))}, {cm['basis'].lower()})", f"₹{fa(a.get('sales'))} Cr"],
        ["EBITDA margin / PAT", f"{fp(a.get('ebitda_margin'))} / ₹{fa(a.get('pat'))} Cr"],
        ["Net worth / Total debt", f"₹{fa(a.get('net_worth'))} Cr / ₹{fa(a.get('total_debt'))} Cr"],
        ["Debt/EBITDA · TOL/TNW", f"{fx(a.get('debt_ebitda'))} · {fx(a.get('tol_tnw'))}"],
        ["Pro forma DSCR · ICR", f"{fx(a.get('dscr'))} · {fx(a.get('icr'))}"]]),
    ]
    return table(["Parameter", "Value"], rows, align_right_from=99)


def facility_table(ctx: Dict[str, Any]) -> str:
    fac, rm = ctx["cma"]["facility"], ctx["rm"]
    p = _rm(rm, "proposal") or {}
    tenor = (f"{p.get('tenor_months')} months" if p.get("tenor_months")
             else f"12 months, renewable (indicative — {RM})" if fac["is_wc"]
             else f"{fac['tenor_years']} years (indicative — {RM})")
    repay = p.get("repayment") or (
        "Non-fund based: funded only on devolvement or invocation" if fac["is_nfb"] else
        "Annual review (revolving)" if fac["is_wc"] else
        f"₹{fac['annual_principal']:,.2f} Cr p.a. over {fac['tenor_years'] - fac['moratorium_years']} years "
        f"(indicative — {RM})")
    rows = [
        ["Facility", fac["type"].replace("_", " ").title()],
        ["Amount (₹ Cr)", f"{fac['amount_cr']:,.2f}"],
        ["Proposal type", p.get("proposal_type") or RM],
        ["Purpose / end-use", p.get("purpose") or RM],
        ["Tenor", tenor],
        ["Moratorium", f"{p.get('moratorium_months')} months" if p.get("moratorium_months") else ("—" if fac["is_wc"] else RM)],
        ["Repayment", repay],
        ["Pricing", p.get("pricing") or RM],
        ["Primary security", _rm(rm, "security", "primary") or RM],
        ["Collateral security", _rm(rm, "security", "collateral") or RM],
        ["Guarantees", _rm(rm, "security", "guarantees") or RM],
    ]
    return table(["Term", "Proposed"], rows, align_right_from=99)


def spread_table(ctx: Dict[str, Any]) -> str:
    cols = _years(ctx["cma"])
    head = ["Particulars (₹ Cr)"] + [_fy(c["year"]) for c in cols]
    spec = [
        ("Net sales", "sales", fa), ("Sales growth", "sales_growth", fp),
        ("EBITDA", "ebitda", fa), ("EBITDA margin", "ebitda_margin", fp),
        ("Other income (incl. exceptional)", "other_income", fa), ("Exceptional items", "exceptional", fa),
        ("Interest", "interest", fa), ("Depreciation", "depreciation", fa),
        ("PBT", "pbt", fa), ("PAT", "pat", fa), ("PAT margin", "pat_margin", fp),
        ("Cash accruals (PAT + Dep)", "cash_accruals", fa),
        ("Net worth (TNW)", "net_worth", fa), ("Term debt (LT + lease)", "term_debt", fa),
        ("Short-term / WC borrowings", "st_debt", fa), ("Total debt", "total_debt", fa),
        ("Total outside liabilities", "tol", fa),
        ("Current assets (approx.)", "current_assets", fa), ("Current liabilities (approx.)", "current_liabilities", fa),
        ("Net fixed assets", "net_block", fa),
        ("Inventory days", "inventory_days", fd), ("Debtor days", "debtor_days", fd),
        ("Creditor days", "payable_days", fd), ("Cash conversion cycle (days)", "ccc", fd),
        ("Total debt / EBITDA", "debt_ebitda", fx), ("Term debt / EBITDA", "term_debt_ebitda", fx),
        ("Total debt / TNW", "debt_equity", fx), ("TOL / TNW", "tol_tnw", fx),
        ("Current ratio (approx.)", "current_ratio", fx), ("Interest coverage (EBITDA)", "icr", fx),
        ("DSCR (pro forma)", "dscr", fx), ("ROCE", "roce", fp),
        ("Operating cash flow", "cfo", fa), ("Capex (net)", "capex", fa), ("Free cash flow", "fcf", fa),
    ]
    rows = [[label] + [fn(c.get(key)) for c in cols] for label, key, fn in spec]
    return table(head, rows)


def gap_note(ctx: Dict[str, Any]) -> str:
    gone = cma_mod.missing_years(ctx["cma"].get("actuals") or [])
    if not gone:
        return ""
    have = [y for y in ((ctx["deep"] or {}).get("standalone") or {}).get("years") or [] if _fy(y) in gone]
    return (f"{' and '.join(gone)} {'is' if len(gone) == 1 else 'are'} missing from the {ctx['cma']['basis'].lower()} accounts in the source. "
            "Growth is not shown for the year after the gap, and averages use only the reported years"
            + ("; the standalone accounts do include it" if len(have) == len(gone) and ctx["cma"]["basis"] != "Standalone" else ""))


def period_note(ctx: Dict[str, Any]) -> str:
    return "; ".join(f"{_fy(y)} accounts cover {m} months (year-end changed): income and cash-flow figures are annualised (× 12/{m}), "
                     "balance-sheet figures are as reported" for y, m in ((ctx["deep"] or {}).get("period_months") or {}).items())


# ── lenders and insurers ─────────────────────────────────────────────────────

FI_RATIOS = [("Return on average assets", "roa", fp), ("Return on average equity", "roe", fp)]


def fi_label(ctx: Dict[str, Any]) -> str:
    return cma_mod.FI_LABEL[ctx["cma"]["fi"]]


def _a(label: str) -> str:
    return ("an " if label[0] in "aeiou" else "a ") + label


def change_lines(ctx: Dict[str, Any]) -> str:
    """Growth rates the model otherwise works out itself, sometimes wrongly ("sales expanded by
    23.3% to 84,962 from 80,803")."""
    def pc(now, was):
        return None if now is None or not was or was < 0 else fp((now - was) / was * 100)
    out = []
    act = ctx["cma"].get("actuals") or []
    names = [("sales", "sales"), ("ebitda", "EBITDA"), ("pat", "PAT"), ("net_worth", "net worth"), ("total_debt", "total debt"),
             ("deposits", "deposits"), ("assets", "total assets")]
    if len(act) > 1 and cma_mod.consecutive(act[-2]["year"], act[-1]["year"]):
        got = [f"{n} {c}" for k, n in names if (c := pc(act[-1].get(k), act[-2].get(k)))]
        if got:
            out.append(f"{_fy(act[-1]['year'])} over {_fy(act[-2]['year'])}: " + ", ".join(got))
    q = (ctx["deep"] or {}).get("quarters") or {}
    per, r = q.get("periods") or [], q.get("rows") or {}
    if len(per) > 1:
        cells = [(n, (r.get(k) or [])[-2:]) for k, n in names[:3]]
        got = [f"{n} {c}" for n, v in cells if len(v) == 2 and (c := pc(v[1], v[0]))]
        if got:
            out.append(f"{per[-1]} over {per[-2]} (sequential): " + ", ".join(got))
    return bullets(out)


def fi_table(ctx: Dict[str, Any]) -> str:
    act, ins = ctx["cma"].get("actuals") or [], ctx["cma"]["fi"] == "insurer"
    spec = [("Total income" if ins else "Revenue (interest and other operating income)", "sales", fa), ("Growth", "sales_growth", fp),
            ("Interest expense", "interest", fa), ("Interest expense / revenue", "interest_share", fp), ("Income net of interest", "nii", fa), ("PBT", "pbt", fa), ("PAT", "pat", fa),
            ("Net worth", "net_worth", fa), ("Deposits", "deposits", fa), ("Borrowings", "total_debt", fa),
            *([("Borrowings + deposits", "funds", fa)] if any(a.get("deposits") for a in act) else []),
            ("Total assets", "assets", fa), ("(Borrowings + deposits) / net worth", "gearing", fx),
            ("Interest expense / average borrowings + deposits", "cost_of_funds", fp), *FI_RATIOS]
    rows = [[l] + [f(a.get(k)) for a in act] for l, k, f in spec if any(a.get(k) is not None for a in act)]
    return table(["₹ Cr"] + [_fy(a["year"]) for a in act], rows)


def fi_quality(deep: Dict[str, Any]) -> Dict[str, Any]:
    """Latest reported gross and net NPA."""
    q = (deep or {}).get("quarters") or {}
    out: Dict[str, Any] = {}
    for k in ("gnpa", "nnpa"):
        hits = [(p, v) for p, v in zip(q.get("periods") or [], (q.get("rows") or {}).get(k) or []) if v is not None]
        if hits:
            out["as_of"], out[k] = hits[-1]
    return out


def fi_tests(ctx: Dict[str, Any]) -> List[List[str]]:
    """[test, reference, latest] — regulatory minima; anything we do not hold is for the RM."""
    q = ctx["cma"].get("fi_quality") or {}
    a = (ctx["cma"].get("actuals") or [{}])[-1]
    if ctx["cma"]["fi"] == "insurer":
        return [["Solvency ratio", ">= 1.50x (IRDAI minimum)", RM], ["Combined ratio / persistency", "RM to set", RM]]
    npa = lambda k: f"{q[k]:.2f}% ({q['as_of']})" if q.get(k) is not None else RM  # noqa: E731
    return [["Capital adequacy (CRAR)", ">= 11.50% incl. capital conservation buffer (RBI)" if ctx["cma"]["fi"] == "bank"
             else ">= 15.00% (RBI, for NBFCs subject to it)", RM],
            ["Gross NPA", "RM to set", npa("gnpa")], ["Net NPA", "RM to set", npa("nnpa")],
            ["(Borrowings + deposits) / net worth", "RM to set", fx(a.get("gearing"))],
            ["Liquidity coverage ratio (LCR)", ">= 100% where applicable (RBI)", RM],
            ["Asset-liability mismatch, up to 1 year", "No material negative gap", RM]]


def fi_tests_table(ctx: Dict[str, Any]) -> str:
    return table(["Test", "Reference", "Latest"], fi_tests(ctx), align_right_from=99)


def fi_basis_md(ctx: Dict[str, Any]) -> str:
    return bullets([f"Basis: **{ctx['cma']['basis']}** financial statements (Screener.in). Verify against audited accounts.",
                    f"The borrower is {_a(fi_label(ctx))}. "
                    + ("Premiums and claims drive its cash flow" if ctx["cma"]["fi"] == "insurer" else
                       "Interest is its main operating cost and borrowings fund its assets") + ", so DSCR, "
                    "debt service projections, stress cases and working-capital limits built for trading and manufacturing companies are not computed, "
                    "and the internal grade model does not apply.", period_note(ctx), gap_note(ctx)])


def fi_rules(ctx: Dict[str, Any]) -> str:
    return (f"\n- THE BORROWER IS A {fi_label(ctx).upper()}. Never use or estimate DSCR, EBITDA, interest coverage, current ratio, working-capital "
            "days, MPBF, free cash flow or debt/EBITDA, even if the section instruction names them. Assess instead: capital adequacy, asset "
            "quality, funding mix and cost, asset-liability maturity, liquidity, earnings (ROA, ROE) and growth. Use only figures in the context; "
            "for the rest write \"[RM to provide: <what>]\". Never list capital adequacy, solvency or liquidity as a strength or call it "
            "adequate unless its ratio is in the context.")


def assumptions_md(ctx: Dict[str, Any]) -> str:
    cm = ctx["cma"]
    if cm.get("fi"):
        return fi_basis_md(ctx)
    a = (cm.get("projections") or {}).get("assumptions") or {}
    fac = cm["facility"]
    items = [
        f"Basis: **{cm['basis']}** financial statements (Screener.in); the borrower entity's standalone "
        f"headline figures are shown in the Group Structure section. Verify against audited accounts.",
        f"Projections ({_fy(((cm.get('projections') or {}).get('rows') or [{}])[0].get('year', ''))} onward) are "
        f"conservative and indicative: sales growth {fp(a.get('sales_growth_pct'))} p.a. (half the {a.get('cagr_years') or 3}-yr CAGR of "
        f"{fp(a.get('hist_cagr_pct'))}, floored at 0% and capped at 10%), EBITDA margin {fp(a.get('ebitda_margin_pct'))} "
        f"({a.get('avg_label') or '3-yr average'}), tax {fp(a.get('tax_rate_pct'))}, dividend payout {fp(a.get('dividend_payout_pct'))}; "
        f"other income and exceptional items excluded.",
        f"Debt: existing term debt of ₹{fa(a.get('existing_term_debt_cr'))} Cr assumed to amortise over "
        f"{EXISTING_DEBT_AMORT_YEARS} years (₹{fa(a.get('existing_principal_pa_cr'))} Cr p.a.); "
        + (f"short-term/WC lines of ₹{fa(a.get('wc_lines_cr'))} Cr assumed to roll over; " if a.get('wc_lines_cr') else "no short-term/WC borrowings; ")
        + f"effective finance-cost rate {fp(a.get('interest_rate_pct'), 2)} (reported finance costs incl. lease and other charges ÷ average debt).",
        (f"Proposed {fac['type'].replace('_', ' ')} of ₹{fac['amount_cr']:,.2f} Cr drawn at the start of the first "
         f"projected year and repaid ₹{fac['annual_principal']:,.2f} Cr p.a."
         + ("" if fac["tenor_from_rm"] else f" (indicative {fac['tenor_years']}-year tenor — {RM} actual tenor)"))
        if not fac["is_wc"] else
        f"Proposed {fac['type'].replace('_', ' ')} limit of ₹{fac['amount_cr']:,.2f} Cr is non-fund based: no drawdown, "
        f"interest or principal is projected. Devolvement would add up to that amount to funded debt."
        if fac["is_nfb"] else
        f"Proposed WC facility of ₹{fac['amount_cr']:,.2f} Cr assumed fully utilised.",
        "" if fac["is_nfb"] else
        f"The proposed facility is priced at {fp(a.get('facility_rate_pct'), 2)} "
        + ("(RM input)." if _rm(ctx["rm"], "proposal", "rate_pct") else f"(indicative — {RM} actual rate)."),
        "Net fixed assets held flat in projections (maintenance capex assumed equal to depreciation); "
        "no growth capex is modelled unless the RM provides a capex plan.",
        "DSCR = (PAT + Depreciation + Interest) / (Interest + scheduled principal of term debt + proposed TL). "
        "Current maturities of long-term debt may be classified within short-term borrowings — obtain the "
        "repayment schedule to firm up DSCR.",
        period_note(ctx), gap_note(ctx),
    ]
    return bullets(items)


def assessment_table(ctx: Dict[str, Any]) -> str:
    asmt = ctx["cma"].get("assessment") or {}
    names = [("sales", "Sales"), ("profitability", "Profitability (EBITDA / PAT)"),
             ("leverage", "Leverage & debt servicing"), ("liquidity", "Liquidity")]
    rows = [[n, asmt[k]["rating"], asmt[k]["basis"]] for k, n in names if k in asmt]
    return table(["Parameter", "Assessment", "Basis"], rows, align_right_from=99)


def rating_line(ctx: Dict[str, Any], key: str, label: str) -> str:
    a = (ctx["cma"].get("assessment") or {}).get(key)
    return f"**{label}: {a['rating']}** — {a['basis']}." if a else ""


def cost_table(ctx: Dict[str, Any]) -> str:
    deep = ctx["deep"]
    rows_d = deep.get("rows") or {}
    yrs = deep.get("years") or []
    spec = [("Material cost", "material_cost_pct"), ("Manufacturing cost", "manufacturing_cost_pct"),
            ("Employee cost", "employee_cost_pct"), ("Other cost", "other_cost_pct"), ("EBITDA margin", "opm_pct")]
    rows = [[lab] + [fp(v) for v in (rows_d.get(k) or [])] for lab, k in spec if any(v is not None for v in rows_d.get(k) or [])]
    return table(["% of sales"] + [_fy(y) for y in yrs], rows)


_REVENUE_SHARE = re.compile(r"(?:of|to) (?:the )?(?:company's |total |net |overall |consolidated |standalone )*(?:revenues?|sales|turnover)\b|(?:revenue|sales) (?:share|mix|contribution)", re.I)


def segment_table(ctx: Dict[str, Any]) -> str:
    segs = _ar_topic(ctx["ar"], "business").get("segments") or []
    rows = []
    for s in [x for x in segs[:12] if x.get("name")]:
        share, note = s.get("share_pct"), s.get("comment")
        # Reports also print market shares and industry penetration; only a share of the company's own revenue goes in the column.
        if share and s.get("revenue_cr") is None and not _REVENUE_SHARE.search(note or ""):
            known = re.search(r"market|industry|penetration", note or "", re.I)
            note = (f"{fp(share)} is not a share of the company's revenue (market or industry figure). " if known
                    else f"{fp(share)} share reported; not stated whether of revenue. ") + (note or "")
            share = None
        rows.append([s["name"], fa(s.get("revenue_cr")), fp(share) if share else "—", clip(note, 300)])
    return table(["Segment / business", "Revenue (₹ Cr)", "Share of revenue", "Comment"], rows, align_right_from=1)


def counterparties_table(items: List[Dict[str, Any]], kind: str) -> str:
    rows = [[i.get("name") or "—", fp(as_number(i.get("share_pct"))), i.get("years") or "—", i.get("remarks") or "—"]
            for i in items if i.get("name")]
    return table([f"Top {kind}", "Share of total", "Relationship (yrs)", "Remarks"], rows, align_right_from=1)


def _pat_basis(ctx: Dict[str, Any], e: Dict[str, Any]) -> str:
    """Whose profit an associate's or JV's figure is: annual reports usually give only the group's share."""
    if e.get("relation") not in ("associate", "joint venture") or as_number(e.get("pat_cr")) is None:
        return ""
    notes = " ".join(str(n) for n in _ar_topic(ctx["ar"], "group").get("notes") or [])
    return "group's share" if re.search(r"attributable to the (?:company|group|parent)|share (?:of|in) (?:the )?(?:profit|loss|net)", notes, re.I) else "basis to verify"


def entity_table(ctx: Dict[str, Any]) -> str:
    ents = (ctx["group"] or {}).get("entities") or []
    rows = []
    order = [k for k, _t in og.COLUMNS]
    for e in sorted(ents, key=lambda x: (order.index(og.column_of(x)), -(as_number(x.get("turnover_cr")) or 0))):
        col = dict(og.COLUMNS)[og.column_of(e)]
        country = e.get("country") or ("India" if str(e.get("currency") or "").upper() == "INR" else "—")
        rows.append([e.get("name"), col.replace("Subsidiaries — ", "Subsidiary — ").replace("Joint ventures & associates", "JV / associate"),
                     country,
                     fp(e.get("holding_pct"), 2) if e.get("holding_pct") is not None else "—",
                     fa(e.get("turnover_cr")), fa(e.get("pat_cr")) + (f" ({_pat_basis(ctx, e)})" if _pat_basis(ctx, e) else ""), fa(e.get("net_worth_cr"))])
    return table(["Entity", "Type", "Country", "Holding", "Turnover (₹ Cr)", "PAT (₹ Cr)", "Net worth (₹ Cr)"],
                 rows, align_right_from=3)


def peer_basis_note(ctx: Dict[str, Any]) -> str:
    b = claims.peer_basis(ctx)
    return "" if not b else (f"The borrower's row in the peer table is not on the consolidated basis used elsewhere in this memorandum: sales of ₹{fa(b[0])} Cr "
                             f"against ₹{fa(b[1])} Cr consolidated in the latest quarter. Read it as standalone.")


def standalone_table(ctx: Dict[str, Any]) -> str:
    sa = (ctx["deep"] or {}).get("standalone") or {}
    yrs, r = sa.get("years") or [], sa.get("rows") or {}
    if not yrs:
        return ""
    spec = [("Net sales", "sales"), ("EBITDA", "ebitda"), ("Interest", "interest"), ("PAT", "pat"),
            ("Net worth", "net_worth"), ("Borrowings", "borrowings"), ("Investments", "investments")]
    if ctx["cma"].get("fi"):
        spec = [x for x in spec if x[1] != "ebitda"]
    rows = [[lab] + [fa(v) for v in r.get(k) or []] for lab, k in spec]
    return table(["Borrower entity — standalone (₹ Cr)"] + [_fy(y) for y in yrs], rows)


def shareholding_table(ctx: Dict[str, Any]) -> str:
    sh = (ctx["deep"] or {}).get("shareholding") or {}
    per, rows_d = sh.get("periods") or [], sh.get("rows") or {}
    rows = []
    for label, vals in rows_d.items():
        fn = (lambda v: f"{int(v):,}" if v is not None else "—") if "Shareholders" in label else (lambda v: fp(v, 2))
        rows.append([label] + [fn(v) for v in vals])
    return table(["Category (% holding)"] + per, rows)


def board_table(ctx: Dict[str, Any]) -> str:
    b = _ar_topic(ctx["ar"], "board").get("directors") or []
    rows = [[d.get("name"), d.get("designation") or "—", d.get("category") or "—", d.get("din") or "—",
             "Pending (RM)"] for d in b if d.get("name")]
    return table(["Director", "Designation", "Category", "DIN", "Defaulter / CIBIL check"], rows, align_right_from=99)


def regulatory_checks_table(ctx: Dict[str, Any]) -> str:
    conduct = _rm(ctx["rm"], "conduct") or {}
    def st(k):
        v = conduct.get(k)
        return v if v else "Pending — RM"
    rows = [
        ["Directors on RBI / CIBIL defaulter or wilful defaulter lists", st("defaulter_checks")],
        ["Litigation by lenders against the borrower or directors", st("litigation")],
        ["Common directorship with defaulting / stressed companies", st("common_directorship")],
        ["Promoters / directors are Politically Exposed Persons", st("pep")],
        ["Relationship of directors with the bank's directors / senior management", st("related_to_bank")],
        ["Promoter shares pledged", st("pledge")],
    ]
    return table(["Check", "Status / remarks"], rows, align_right_from=99)


def quarter_table(ctx: Dict[str, Any]) -> str:
    q = (ctx["deep"] or {}).get("quarters") or {}
    per, r = q.get("periods") or [], q.get("rows") or {}
    if not per:
        return ""
    keep = per[-5:]
    off = len(per) - len(keep)
    def yoy(key, i):
        j = off + i
        cur = (r.get(key) or [None] * len(per))[j]
        prev = (r.get(key) or [None] * len(per))[j - 4] if j - 4 >= 0 else None
        return fp((cur - prev) / abs(prev) * 100) if cur is not None and prev not in (None, 0) else "—"
    spec = [("Sales", "sales", fa), ("EBITDA", "ebitda", fa), ("EBITDA margin", "opm_pct", fp),
            ("Other income", "other_income", fa), ("Interest", "interest", fa), ("Depreciation", "depreciation", fa),
            ("PBT", "pbt", fa), ("PAT", "pat", fa)]
    if ctx["cma"].get("fi"):
        spec = [("Revenue", "sales", fa), *spec[4:5], *spec[6:], ("Gross NPA", "gnpa", lambda v: fp(v, 2)), ("Net NPA", "nnpa", lambda v: fp(v, 2))]
        spec = [x for x in spec if any(v is not None for v in r.get(x[1]) or [])]
    rows = [[lab] + [fn((r.get(k) or [None] * len(per))[off + i]) for i in range(len(keep))] for lab, k, fn in spec]
    rows.append(["Sales growth YoY"] + [yoy("sales", i) for i in range(len(keep))])
    rows.append(["PAT growth YoY"] + [yoy("pat", i) for i in range(len(keep))])
    return table(["Quarter (₹ Cr)"] + keep, rows)


def debt_table(ctx: Dict[str, Any]) -> str:
    act = ctx["cma"].get("actuals") or []
    spec = [("Long-term borrowings + leases", "term_debt", fa), ("Short-term / WC borrowings", "st_debt", fa),
            ("Total debt", "total_debt", fa), ("Net worth", "net_worth", fa), ("Total debt / TNW", "debt_equity", fx),
            ("Total debt / EBITDA", "debt_ebitda", fx), ("Interest coverage (EBITDA)", "icr", fx),
            ("DSCR (pro forma)", "dscr", fx), ("FACR (NFA / term debt + proposed TL)", "facr", fx)]
    return table(["₹ Cr"] + [_fy(a["year"]) for a in act], [[l] + [f(a.get(k)) for a in act] for l, k, f in spec])


def instruments_table(ctx: Dict[str, Any]) -> str:
    ins = _ar_topic(ctx["ar"], "borrowings").get("instruments") or []
    seen, rows = set(), []
    for i in ins:
        key = (i.get("type"), i.get("amount_cr"))
        if key in seen or not i.get("type"):
            continue
        seen.add(key)
        rows.append([i.get("type"), "Secured" if i.get("secured") else "Unsecured" if i.get("secured") is False else "—",
                     fa(i.get("amount_cr")), i.get("pricing") or "—", clip(i.get("repayment"), 160),
                     clip(i.get("covenant_or_trigger") or i.get("security"), 300)])
    return table(["Instrument", "Nature", "Amount (₹ Cr)", "Pricing", "Repayment", "Security / trigger"],
                 rows[:14], align_right_from=2)


def covenant_test_table(ctx: Dict[str, Any]) -> str:
    rv = ctx["ratios"]
    last = (ctx["cma"].get("actuals") or [{}])[-1]
    rows = []
    for key, label, op, thr, unit in claims.TESTED:
        v = as_number(rv.get(key))
        base = {"tol_tnw": ("net_worth", "Negative net worth"), "debt_equity": ("net_worth", "Negative net worth"),
                "debt_ebitda": ("ebitda", "Negative EBITDA")}.get(key)
        if v is None and base and (last.get(base[0]) or 0) < 0:
            rows.append([f"{label} {op} {thr:.2f}{unit}", base[1], "Not complied"])
            continue
        if v is None:
            rows.append([f"{label} {op} {thr:.2f}{unit}", "Not computable", "To be tested on audited CMA"])
            continue
        ok = v <= thr if op == "<=" else v >= thr
        status = "Complied" if ok else "Not complied"
        if key == "current_ratio" and not ok:
            # Screener's split of current items is approximate; never call this a breach.
            status = "Below benchmark on approx. classification — verify from audited balance sheet"
        rows.append([f"{label} {op} {thr:.2f}{unit}", f"{v:.2f}{unit}", status])
    return table(["Covenant", "Latest actual", "Status"], rows, align_right_from=1)


def liquidity_table(ctx: Dict[str, Any]) -> str:
    act = ctx["cma"].get("actuals") or []
    spec = [("Inventories", "inventories", fa), ("Trade receivables", "receivables", fa), ("Cash & equivalents", "cash", fa),
            ("Total current assets (approx.)", "current_assets", fa), ("Trade payables", "trade_payables", fa),
            ("Short-term borrowings", "st_debt", fa), ("Total current liabilities (approx.)", "current_liabilities", fa),
            ("Net working capital", "nwc", fa), ("Current ratio", "current_ratio", fx),
            ("Inventory days", "inventory_days", fd), ("Debtor days", "debtor_days", fd),
            ("Creditor days", "payable_days", fd), ("Cash conversion cycle", "ccc", fd)]
    return table(["₹ Cr / days"] + [_fy(a["year"]) for a in act], [[l] + [f(a.get(k)) for a in act] for l, k, f in spec])


def cashflow_table(ctx: Dict[str, Any]) -> str:
    act = ctx["cma"].get("actuals") or []
    spec = [("Cash accruals (PAT + Dep)", "cash_accruals"), ("Working-capital changes", "wc_change"),
            ("Operating cash flow", "cfo"), ("Capex (net)", "capex"), ("Free cash flow", "fcf")]
    return table(["₹ Cr"] + [_fy(a["year"]) for a in act], [[l] + [fa(a.get(k)) for a in act] for l, k in spec])


def repayment_table(ctx: Dict[str, Any]) -> str:
    rows_p = (ctx["cma"].get("projections") or {}).get("rows") or []
    if ctx["cma"]["facility"]["is_wc"] or not rows_p:
        return ""
    rows = [[_fy(r["year"]), fa(r["tl_opening"]), fa(r["principal_tl"]), fa(r["tl_closing"]), fa(r["tl_interest"]),
             fa(r["principal_existing"]), fa(r["cash_accruals"]), fx(r["dscr"])] for r in rows_p]
    return table(["Year", "Proposed TL opening", "TL principal", "TL closing", "TL interest (est.)",
                  "Existing term-debt principal", "Cash accruals", "DSCR (all debt)"], rows)


def mpbf_table(ctx: Dict[str, Any]) -> str:
    m = ctx["cma"].get("mpbf") or {}
    if not m:
        return ""
    rows = [["Total current assets (approx.)", fa(m["current_assets"])],
            ["Less: current liabilities other than bank borrowings", fa(m["cl_ex_bank"])],
            ["Working capital gap (WCG)", fa(m["wcg"])], ["Less: 25% of current assets (margin)", fa(m["margin_25pct_ca"])],
            ["Maximum permissible bank finance (MPBF)", fa(m["mpbf"])],
            ["Existing short-term / WC borrowings", fa(m["existing_wc_borrowings"])],
            ["Proposed WC facility" if not ctx["cma"]["facility"]["is_nfb"] else "Proposed facility (non-fund based)", fa(m["proposed"])], ["Headroom / (excess)", fa(m["headroom"])]]
    return table([f"Tandon Method II — {_fy(m.get('year'))} (₹ Cr)", "Amount"], rows)


def sensitivity_table(ctx: Dict[str, Any]) -> str:
    s = ctx["cma"].get("sensitivity") or []
    rows = [[r["scenario"], fa(r["sales"]), fa(r["ebitda"]), fa(r["pat"]), fx(r["icr"]), fx(r["dscr"])] for r in s]
    yr = _fy((((ctx["cma"].get("projections") or {}).get("rows") or [{}])[0]).get("year", ""))
    return table([f"Scenario ({yr})", "Sales", "EBITDA", "PAT", "ICR", "DSCR"], rows)


def stress_split(ctx: Dict[str, Any]) -> str:
    """Which stress cases breach the DSCR benchmark, so the model need not compare numbers."""
    s = [r for r in (ctx["cma"].get("sensitivity") or [])[1:] if r.get("dscr") is not None]
    names = lambda rows: "; ".join(f"{r['scenario']} ({fx(r['dscr'])})" for r in rows) or "none"  # noqa: E731
    return (f"Below 1.25x: {names([r for r in s if r['dscr'] < 1.25])}. "
            f"At or above 1.25x: {names([r for r in s if r['dscr'] >= 1.25])}.")


def ratings_table(ctx: Dict[str, Any]) -> str:
    rs = _ar_topic(ctx["ar"], "ratings").get("ratings") or []
    rows = [[r.get("agency"), clip(r.get("facility"), 140), r.get("rating") or "—", r.get("outlook") or "—",
             r.get("action") or "—", r.get("as_of") or "—"] for r in rs if r.get("agency")]
    return table(["Agency", "Facility / instrument", "Rating", "Outlook", "Action", "As of"], rows, align_right_from=99)


def lenders_table(ctx: Dict[str, Any]) -> str:
    rows_in = _rm(ctx["rm"], "banking") or []
    if rows_in:
        rows = [[b.get("bank"), b.get("facility"), fa(as_number(b.get("sanctioned_cr"))), fa(as_number(b.get("outstanding_cr"))),
                 b.get("security") or "—", b.get("remarks") or "—"] for b in rows_in if b.get("bank")]
        return table(["Lender", "Facility", "Sanctioned (₹ Cr)", "Outstanding (₹ Cr)", "Security", "Remarks"], rows, align_right_from=2)
    a = (ctx["cma"].get("actuals") or [{}])[-1]
    if ctx["cma"].get("fi"):
        return table(["Lender", "Facility", "Sanctioned (₹ Cr)", "Outstanding (₹ Cr)", "Security", "Remarks"],
                     [[RM + " — lender-wise break-up", "All borrowings", "—", fa(a.get("total_debt")), "—",
                       f"Per balance sheet {_fy(a.get('year'))}"]], align_right_from=2)
    rows = [[RM + " — lender-wise break-up", "Term loans / NCDs / ECB", "—", fa(a.get("term_debt")), "—",
             f"Per balance sheet {_fy(a.get('year'))}"],
            [RM + " — consortium / multiple banking", "Working capital (FB + NFB)", "—", fa(a.get("st_debt")), "—",
             "Short-term borrowings per balance sheet"]]
    return table(["Lender", "Facility", "Sanctioned (₹ Cr)", "Outstanding (₹ Cr)", "Security", "Remarks"], rows, align_right_from=2)


def _reported(item: Dict[str, Any], field: str, unit_key: str = "unit") -> str:
    """₹ crore, or the amount as the report gives it: a dash would read as nil."""
    if item.get(field + "_cr") is None and item.get(field) not in (None, ""):
        return f"{item[field]} {item.get(unit_key) or '(unit not stated)'} — verify"
    return fa(item.get(field + "_cr"))


def contingent_table(ctx: Dict[str, Any]) -> str:
    c = _ar_topic(ctx["ar"], "contingent")
    rows = [[i.get("nature"), _reported(i, "current_year"), _reported(i, "previous_year")] for i in c.get("items") or [] if i.get("nature")]
    if c.get("capital_commitments_cr") is not None or c.get("capital_commitments"):
        rows.append(["Capital commitments (not provided for)", _reported(c, "capital_commitments", "capital_commitments_unit"), "—"])
    return table([f"Contingent liabilities & commitments ({c.get('basis') or 'per annual report'})", "Current year (₹ Cr)",
                  "Previous year (₹ Cr)"], rows)


def rpt_table(ctx: Dict[str, Any]) -> str:
    items = _ar_topic(ctx["ar"], "related_party").get("items") or []
    items = sorted([i for i in items if i.get("party")], key=lambda i: -(as_number(i.get("amount_cr")) or 0))[:12]
    rows = [[i.get("party"), i.get("relationship") or "—", i.get("nature") or "—", _reported(i, "amount")] for i in items]
    return table(["Related party", "Relationship", "Nature", "Amount (₹ Cr)"], rows, align_right_from=3)


_CARO_GIVEN = re.compile(r"loans?[\w ,]{0,30}\b(?:granted|given|provided)\b|(?:grant(?:ed)?|given|provided)\b[\w ,]{0,20}\bloans?\b|nature of loans|stipulated|"
                         r"repayments or receipts|investments? made|sections? 185", re.I)
_CARO_OWN = re.compile(r"default|lenders?\b|borrowings?\b|term loans?\b|short[- ]term (?:funds|basis)|raised (?:any )?(?:loans?|funds|money)", re.I)


def _caro_groups(remarks: List[Any]) -> Tuple[List[str], List[str], List[str]]:
    """(own borrowings, loans and investments the company made, everything else)."""
    own, given, other = [], [], []
    for r in map(str, remarks):
        (given if _CARO_GIVEN.search(r) else own if _CARO_OWN.search(r) else other).append(r)
    return own, given, other


CARO_UNREAD = "Not found in the extracted pages, so neither adverse remarks nor a clean report can be stated; verify in the auditor's report."


def _caro_read(a: Dict[str, Any]) -> bool:
    """Whether the CARO annexure was among the pages read: an empty extract is not a clean report."""
    return bool(a.get("caro_observations") or a.get("caro_confirmations"))


def auditor_md(ctx: Dict[str, Any]) -> str:
    a = _ar_topic(ctx["ar"], "auditor")
    if not a:
        return ""
    lines = [f"**Statutory auditor:** {a.get('auditor') or '—'} · **Opinion:** {(a.get('opinion') or '—').title()}"]
    for label, key in (("Qualifications", "qualifications"), ("Emphasis of matter", "emphasis_of_matter"),
                       ("Key audit matters", "key_audit_matters"), ("CARO adverse remarks", "caro_observations")):
        vals = a.get(key) or []
        if key == "caro_observations" and not _caro_read(a):
            continue
        lines.append(f"**{label}:** " + ("None reported." if not vals else ""))
        if vals:
            lines.append(bullets([str(v) for v in vals[:6]]))
    if not _caro_read(a):
        lines.append(f"**CARO report:** {CARO_UNREAD}")
        return "\n\n".join(lines)
    own, given, other = _caro_groups(a.get("caro_confirmations") or [])
    lines.append("**CARO — the company's own borrowings:** " + ("" if own else "The pages read do not cover repayment to lenders (a gap in the extract, "
                                                                "not a finding of the auditor); verify in the auditor's report."))
    for label, vals in (("", own), ("**CARO — loans and investments made by the company (not its own borrowings):**", given), ("**CARO — other confirmations:**", other)):
        if vals:
            lines += [label] * bool(label) + [bullets(vals[:6])]
    return "\n\n".join(lines)


def due_diligence_table(ctx: Dict[str, Any]) -> str:
    ar, rm = ctx["ar"], ctx["rm"]
    conduct = _rm(rm, "conduct") or {}
    fy = ar.get("fiscal_year") or "latest"
    ratings = _ar_topic(ar, "ratings").get("ratings") or []
    aud = _ar_topic(ar, "auditor")
    caro = aud.get("caro_observations") or []
    refs = _rm(rm, "references") or []
    def pend(k, label="Pending — RM"):
        return ("Done", conduct[k]) if conduct.get(k) else (label, "")
    rows = [
        ["External credit rating", "Done" if ratings else "Pending — RM",
         f"Annual report {fy}: {rating_summary(ar)}" if ratings else ""],
        ["Statutory auditor's opinion", "Done" if aud else "Pending — RM",
         f"{(aud.get('opinion') or '—').title()} opinion; {len(aud.get('key_audit_matters') or [])} key audit matter(s)" if aud else ""],
        ["CARO adverse remarks", "Done" if _caro_read(aud) else "Pending — RM",
         f"{len(caro)} remark(s) — see Contingent Liabilities section" if _caro_read(aud) else "CARO report not found in the extracted pages" if aud else ""],
        ["Contingent liabilities", "Done" if _ar_topic(ar, "contingent") else "Pending — RM", "Annual report notes" if _ar_topic(ar, "contingent") else ""],
        ["Adverse news / litigation (web)", "Done" if ctx.get("research") else "Pending", "Web research brief — see Key Risks" if ctx.get("research") else ""],
        ["CIBIL / CMR", *pend("cibil_cmr")],
        ["CRILC / SMA status", *pend("crilc")],
        ["RBI defaulter / wilful defaulter lists", *pend("defaulter_checks")],
        ["MCA defaulter list & ROC charge search", *pend("roc_charges")],
        ["AML / sanctions screening", *pend("aml")],
        ["GST filing regularity", *pend("gst")],
        ["Promoter pledge", *pend("pledge")],
        ["Account conduct with existing lenders", *pend("account_conduct")],
        ["Reference checks", "Done" if refs else "Pending — RM", f"{len(refs)} reference(s) recorded" if refs else ""],
        ["Site / plant visit", *pend("site_visit")],
    ]
    if ctx["cma"]["facility"]["is_wc"]:
        rows.append(["Stock audit / stock statement", *pend("stock_audit")])
    return table(["Check", "Status", "Source / remarks"], rows, align_right_from=99)


def financial_covenants_table() -> str:
    rows = [[label, f"{op} {thr:.2f}{unit}", "Annual (audited) / half-yearly"] for _k, label, op, thr, unit in COVENANTS]
    rows.append(["Total Debt / EBITDA", "<= 3.50x", "Annual (audited)"])
    return table(["Financial covenant", "Threshold", "Testing"], rows, align_right_from=99)


def general_covenants_table(ctx: Dict[str, Any]) -> str:
    fac = ctx["cma"]["facility"]
    rows = [
        ["Insurance of assets charged to the bank (bank clause)", "Annual"],
        ["Audited financials within 180 days; quarterly results / call report within 45 days", "Annual / quarterly"],
        ["External rating to be maintained; downgrade by two notches triggers review", "Ongoing"],
        ["No change in shareholding / management control without prior consent", "Ongoing"],
        ["Unsecured loans from promoters / group subordinated to bank debt", "Ongoing"],
        ["Site / plant visit", "Annual"],
    ]
    if fac["is_wc"]:
        rows.insert(1, ["Monthly stock & book-debt statements; stock audit", "Monthly / annual"])
    else:
        rows.insert(1, ["End-use certificate from statutory auditor", "Within 90 days of disbursement"])
    return table(["General covenant", "Frequency"], rows, align_right_from=99)


def info_requests(ctx: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """(priority, item, why / where used)."""
    rm, fac, ar = ctx["rm"], ctx["cma"]["facility"], ctx["ar"]
    p = _rm(rm, "proposal") or {}
    sec = _rm(rm, "security") or {}
    conduct = _rm(rm, "conduct") or {}
    out = []
    def need(cond, pri, item, why):
        if cond:
            out.append((pri, item, why))
    need(not p.get("purpose"), "Before sanction", "Purpose / end-use of the facility", "Proposal; end-use covenant")
    need(not p.get("tenor_months") and not fac["is_wc"], "Before sanction", "Tenor, moratorium and repayment schedule",
         "Projections and DSCR use an indicative 5-year tenor" if not ctx["cma"].get("fi") else "Repayment terms")
    need(not p.get("pricing"), "Before sanction", "Pricing (benchmark + spread) and fees", "Proposal")
    need(not sec.get("primary"), "Before sanction", "Primary security and charge type (exclusive / pari passu)", "Security snapshot")
    need(not sec.get("collateral"), "Before sanction", "Collateral details with valuation and date", "Security cover")
    need(not sec.get("guarantees"), "Before sanction", "Personal / corporate guarantees with guarantor net worth", "Security")
    gone = cma_mod.missing_years(ctx["cma"].get("actuals") or [])
    need(gone, "Before sanction", f"Audited {ctx['cma']['basis'].lower()} accounts for {' and '.join(gone)}",
         "Missing from the source; growth rates and averages skip it")
    need(not _rm(rm, "banking"), "Before sanction", "Lender-wise banking arrangement (FB/NFB/TL: sanctioned, outstanding, security)",
         "Banking arrangement; system exposure")
    fi = ctx["cma"].get("fi")
    need(not fi, "Before sanction", "Repayment schedule of existing term debt (incl. current maturities)",
         "Firms up DSCR (currently estimated at term debt / 5)")
    need(fi in ("bank", "nbfc"), "Before sanction", "CRAR (Tier I and II), gross / net NPA, provision cover and stage-wise loans",
         "Capital and asset-quality tests")
    need(fi in ("bank", "nbfc"), "Before sanction", "Asset-liability maturity statement, LCR and undrawn bank lines", "Funding and liquidity")
    need(fi in ("bank", "nbfc"), "Before sanction", "Loan book by product, geography and ticket size, with the 10 largest exposures", "Concentration risk")
    need(fi == "insurer", "Before sanction", "Solvency ratio, combined ratio / persistency, claims and investment-portfolio quality", "Solvency assessment")
    need(not conduct.get("cibil_cmr"), "Before sanction", "CIBIL / CMR report of the borrower", "Due diligence")
    need(not conduct.get("crilc"), "Before sanction", "CRILC SMA status and exposure report", "Due diligence")
    need(not conduct.get("defaulter_checks"), "Before sanction", "RBI / CIBIL defaulter and wilful-defaulter checks on company and directors",
         "Board table; due diligence")
    need(not conduct.get("account_conduct"), "Before sanction", "Account conduct with existing lenders (overdues, devolvements, overdrawings)",
         "Banking arrangement")
    need(not conduct.get("roc_charges"), "Before sanction", "ROC charge search", "Security; existing charges")
    need(not (ctx.get("group") or {}).get("verified"), "Before sanction", "Confirm the group structure (organogram) shown",
         "Group Structure (auto-extracted from annual report)")
    need(not conduct.get("pledge"), "For completeness", "Promoter shareholding pledge status", "Shareholding")
    need(not _rm(rm, "customers"), "For completeness", "Top 10 customers with share of sales and relationship vintage",
         "Business profile; concentration risk")
    need(not _rm(rm, "suppliers"), "For completeness", "Top 10 suppliers with share of purchases", "Business profile")
    need(not _ar_topic(ar, "business").get("segments"), "For completeness", "Product / segment-wise revenue split (volume and value)",
         "Revenue analysis")
    need(not _rm(rm, "references"), "For completeness", "Reference checks (banker, customer, supplier)", "Reference check")
    need(not conduct.get("site_visit"), "For completeness", "Site / plant visit report", "Due diligence")
    need(fac["is_wc"] and not _rm(rm, "working_capital", "stock_statement_date"), "Before sanction",
         "Latest stock statement and debtor ageing (< 90 / > 90 days)", "Drawing power / MPBF")
    need(not ar.get("topics"), "Before sanction", "Latest audited annual report (could not be analysed automatically)",
         "Ratings, borrowings, contingent liabilities, auditor observations")
    return out


def info_required_md(ctx: Dict[str, Any]) -> str:
    items = info_requests(ctx)
    if not items:
        return "All information requested for this CAM has been provided."
    rows = [[str(i + 1), pri, item, why] for i, (pri, item, why) in enumerate(items)]
    return ("_The items below could not be sourced from public data. Fill them in the Data Room (RM Inputs) "
            "and regenerate the CAM; each item replaces the matching “[RM to provide]” placeholder._\n\n"
            + table(["#", "Priority", "Information", "Used in / why"], rows, align_right_from=99))


def reference_md(ctx: Dict[str, Any]) -> str:
    refs = _rm(ctx["rm"], "references") or []
    rows = [[r.get("party") or "—", r.get("relationship") or "—", r.get("contact") or "—", r.get("date") or "—",
             r.get("feedback") or "—"] for r in refs]
    if not rows:
        rows = [["", "Banker", "", "", ""], ["", "Customer", "", "", ""], ["", "Supplier", "", "", ""]]
    return ("_" + ("Recorded by the RM." if refs else "To be completed by the RM as part of due diligence.") + "_\n\n"
            + table(["Counterparty", "Relationship", "Contact person", "Date of check", "Key feedback"], rows, align_right_from=99))


# ── LLM context ──────────────────────────────────────────────────────────────

def _spread_text(ctx: Dict[str, Any]) -> str:
    return spread_table(ctx)


def build_context(ctx: Dict[str, Any]) -> str:
    cm, ar, rm = ctx["cma"], ctx["ar"], ctx["rm"]
    fac = cm["facility"]
    fi, last = cm.get("fi"), (cm.get("actuals") or [{}])[-1]
    owed = as_number(last.get("total_debt"))
    parts = [
        f"BORROWER: {ctx['company']} | SECTOR: {ctx.get('sector') or '—'} | FINANCIAL BASIS: {cm['basis']}",
        f"PROPOSED FACILITY (use exactly): {fac['type'].replace('_', ' ').title()} of ₹{fac['amount_cr']:,.2f} Cr",
        "FACILITY TERMS:\n" + facility_table(ctx),
        "ABOUT (Screener): " + ((ctx.get("about") or "")[:600] or "—"),
        "SCREENER KEY POINTS (borrower STANDALONE page — do not mix with consolidated figures): "
        # Screener's stock-tip lines ("expected to give good quarter") are not credit evidence.
        + " | ".join(k for k in ctx.get("key_points") or [] if not re.search(r"expected to|stock is|book value", k, re.I)),
        *(["LENDER / INSURER FINANCIALS:\n" + fi_table(ctx), "PRUDENTIAL TESTS:\n" + fi_tests_table(ctx)] if fi else [
          "SUMMARY SPREAD (₹ Cr; E = projected):\n" + _spread_text(ctx)]),
        (f"TOTAL DEBT INCLUDING THE PROPOSAL IF FULLY DRAWN: ₹{fa(owed + fac['amount_cr'])} Cr" if owed is not None else ""),
        "BASIS AND ASSUMPTIONS:\n" + assumptions_md(ctx),
        *([] if fi else ["PARAMETER ASSESSMENT (deterministic — use these ratings verbatim):\n" + assessment_table(ctx),
                         "COST STRUCTURE:\n" + cost_table(ctx)]),
        "QUARTERLY RESULTS:\n" + quarter_table(ctx),
        "CHANGES (use these; do not work out growth rates yourself):\n" + change_lines(ctx),
        "SHAREHOLDING:\n" + shareholding_table(ctx),
        *([] if fi else ["SENSITIVITY (first projected year):\n" + sensitivity_table(ctx) + "\n" + stress_split(ctx),
                         "COVENANT TESTING:\n" + covenant_test_table(ctx)]),
    ]
    if ctx["flags"]:
        parts.append("RISK FLAGS (computed; every High flag must be addressed in Key Risks and Recommendation):\n"
                     + bullets([f"{f['severity'].upper()} — {f['title']}: {f['description']}" for f in ctx["flags"]]))
    d = ctx["decision"]
    parts.append(f"CREDIT STANCE (computed from the figures; explain it, never restate it as approve or decline): {d['headline']}\n"
                 + bullets(d["reasons"] + d["watch"]))
    if fi:
        pass
    elif fac["is_wc"]:
        parts.append("MPBF:\n" + mpbf_table(ctx))
    else:
        parts.append("PROPOSED TL REPAYMENT & DSCR BY YEAR:\n" + repayment_table(ctx))
    segs = (ctx["deep"] or {}).get("segments") or {}
    if segs:
        parts.append(f"REPORTED SEGMENTS (names only): business {segs.get('business')}, geography {segs.get('geography')}")
    t = (ar or {}).get("topics") or {}
    if t:
        parts.append(f"ANNUAL REPORT {ar.get('fiscal_year') or ''} — extracted facts (cite as 'annual report'):")
        if t.get("business"):
            b = t["business"]
            parts.append("BUSINESS: " + str({k: b.get(k) for k in ("overview", "geography", "plants_and_capacity",
                                                                    "key_customers", "order_book", "capex_plans",
                                                                    "highlights", "risks", "outlook")})[:6000])
            parts.append("SEGMENTS:\n" + segment_table(ctx))
        if t.get("industry"):
            parts.append("INDUSTRY: " + str(t["industry"])[:3500])
        if t.get("ratings"):
            parts.append("CREDIT RATINGS:\n" + ratings_table(ctx))
        if t.get("borrowings"):
            parts.append("BORROWING INSTRUMENTS:\n" + instruments_table(ctx)
                         + f"\nSecurity summary: {t['borrowings'].get('security_summary') or '—'}; notes: "
                         + "; ".join((t['borrowings'].get('notes') or [])[:4]))
        if t.get("contingent"):
            parts.append("CONTINGENT LIABILITIES:\n" + contingent_table(ctx))
        if t.get("related_party"):
            parts.append("RELATED PARTY TRANSACTIONS:\n" + rpt_table(ctx))
        if t.get("auditor"):
            parts.append("AUDITOR:\n" + auditor_md(ctx))
        if t.get("board"):
            parts.append("BOARD:\n" + board_table(ctx))
    else:
        parts.append("ANNUAL REPORT: not analysed — treat business, rating, borrowing and audit details as [RM to provide].")
    g = ctx.get("group") or {}
    if g.get("entities"):
        ents = g["entities"]
        losses = [e for e in ents if (as_number(e.get("pat_cr")) or 0) < 0]
        big = sorted(ents, key=lambda e: -(as_number(e.get("turnover_cr")) or 0))[:8]
        pat = lambda e: f"PAT ₹{fa(e.get('pat_cr'))} Cr" + (f", {_pat_basis(ctx, e)}" if _pat_basis(ctx, e) else "")  # noqa: E731
        parts.append(f"GROUP STRUCTURE ({'verified by RM' if g.get('verified') else 'auto-extracted, unverified'}): "
                     f"{len(ents)} entities; promoter holding {g.get('promoter_holding_pct')}%. Largest by turnover: "
                     + "; ".join(f"{e['name']} ({e.get('holding_pct')}%, turnover ₹{fa(e.get('turnover_cr'))} Cr, {pat(e)})" for e in big)
                     + ". Loss-making: " + "; ".join(f"{e['name']} ({pat(e)})" for e in sorted(losses, key=lambda e: as_number(e.get('pat_cr')) or 0)[:8]))
    sa = standalone_table(ctx)
    if sa:
        parts.append("BORROWER ENTITY STANDALONE:\n" + sa)
    parts.append("RM INPUTS: " + (str(rm)[:5000] if rm else "none provided — use [RM to provide: <item>] where needed"))
    peers = peer_table(ctx["fin"]) if ctx["fin"].get("peers") else ""
    parts.append("PEERS (Screener, latest quarter):\n" + (peers or "not available") + "\n" + peer_basis_note(ctx))
    if ctx.get("research"):
        parts.append("WEB RESEARCH BRIEF (claims tagged 'from LLM knowledge — verify' are unverified):\n" + ctx["research"][:10000])
    cov = "; ".join(f"{label} {op} {thr:.2f}{unit}" for _k, label, op, thr, unit in COVENANTS) + "; Total Debt/EBITDA <= 3.50x"
    if not fi:
        parts.append("STANDARD FINANCIAL COVENANTS: " + cov)
    return "\n\n".join(p for p in parts if p)


RULES = """WRITING RULES (a bank credit committee reads this):
- Analyse, do not describe. For every trend give the figure, the change, the driver and what it means for repayment.
- Cite figures exactly as they appear in the context tables (₹ Cr, Indian grouping, whole crore from ₹100 Cr).
- Use short paragraphs and bullet points. Bold at most one short phrase per paragraph, never a whole sentence.
- State the weakness before the comfort. If a stress case breaches a benchmark, say so in the same sentence as the base case.
- Never write "approve", "decline" or "recommend sanction": the recommendation line is computed and inserted for you.
- When you quote a growth rate, name its period exactly as the context does (a 3-yr CAGR is not a 5-yr CAGR). When you
  quote a stress result, name the scenario it belongs to.
- Never restate a table that is already shown — interpret it.
- Use the deterministic Assessment ratings verbatim; never invent another rating.
- Where information is not in the context, write "[RM to provide: <what>]" — never guess names, amounts, ratings,
  customers, lenders or events. Statements tagged "(from LLM knowledge — verify)" are unverified: do not use them as facts.
- Equity-market metrics (share price, P/E, valuation) are not credit factors.
- The PURPOSE / END-USE of the facility is unknown unless FACILITY TERMS state it: write "[RM to provide: purpose]".
  Never write capex, growth plans, general corporate purposes or any other purpose on your own.
- Account conduct, CIBIL/CRILC status, defaults and wilful-defaulter status come ONLY from RM INPUTS or from the
  auditor's CARO confirmations (cite them as "per the statutory auditor's CARO report"); otherwise write
  "[RM to provide: ...]". Never state on your own that conduct is satisfactory or that there is no default history.
  Only the CARO lines on the company's OWN BORROWINGS say how it repays lenders; lines on loans it made describe other
  parties repaying the company.
- An associate's or joint venture's profit or loss marked "group's share" is not that entity's own result: say "the group's
  share of the loss". Where it is marked "basis to verify", say so.
- Market shares and industry figures: say whether the figure belongs to the borrower or to the industry segment.
- Zero amounts are "nil" in prose, never "₹0.0 Cr".
- The current ratio is APPROXIMATE (Screener's classification of current items): say "on an approximate classification, to
  be verified from the audited balance sheet" — never a covenant breach. Call it tight only when it is below 1.33x.
- The accounts come from Screener.in and are not verified or audited here: never call them verified.
- Quote a PAT that includes an exceptional item or unusual other income together with that item, above all as a strength.
- Annual-report notes are often in ₹ million: convert to ₹ crore (divide by 10) before quoting.
- Growth figures: YoY compares with the immediately previous year in the spread; quote that year's figure.
- Say "standalone" or "consolidated" whenever the two appear in one section, and never pair an amount on one basis with a
  growth rate, ratio or interest cost on the other.
- "Turned positive", "recovery", "steady" and "consistent growth" must hold for every year in the spread: check the year before.
- Measured language: no absolutes or praise such as "minimal risk", "fully supported", "robust", "exceptional", "seamless";
  state the cushion with numbers instead.
- Never repeat these instructions or name context blocks (e.g. "SUMMARY SPREAD") in the text.
- No headings unless the section instruction asks for them."""

PROMPTS: Dict[str, str] = {
    "proposed_structure": "Current proposal (120-200 words): what is proposed and why, structure, repayment source, security, "
                          "pricing basis; then 3-5 bullets of actionables / conditions the RM must close before sanction.",
    "business_profile": "Company & business profile (300-450 words, bullets welcome): incorporation & vintage, products and "
                        "segments with revenue figures, geography and export share, plants/capacity, key customers and "
                        "industries served, supply side / raw materials, recent developments (acquisitions, restructuring, "
                        "new businesses) and their credit relevance. Mark customer/supplier concentration as [RM to provide] "
                        "if not in the context.",
    "group_organogram": "Group structure commentary (180-280 words): ownership chain (promoter holding %), number and type of "
                        "entities, the material subsidiaries by turnover and their profitability, loss-making entities and the "
                        "support the borrower extends to them (guarantees, loans, investments from related-party data), "
                        "contribution of overseas operations, and whether the structure needs RM verification.",
    "promoter_background": "Management evaluation (200-300 words): promoters and their track record, board composition "
                           "(executive / independent mix from the board data), shareholding trend and what it signals, "
                           "KMP remuneration if material, governance observations from the auditor data.",
    "industry_analysis": "Industry outlook (250-380 words, bullets): demand drivers by end market, current cycle position, "
                         "export markets and trade-policy exposure, input cost dynamics, regulatory/policy factors, "
                         "competitive landscape, and the specific impact on this borrower. Cite figures from the annual "
                         "report industry discussion and research.",
    "financial_analysis": "Overall financial commentary (200-300 words): the 5-year story in four bullets (scale, margins, "
                          "leverage, cash generation), the quality of earnings (exceptional items, other income), and the key "
                          "takeaway for this proposal. Do not repeat the spread table.",
    "sales_profitability": "Revenue & profitability analysis (300-420 words). Two sub-parts with bold labels "
                           "'Sales' and 'Profitability': YoY and CAGR growth, drivers by segment/geography, quarter trend; "
                           "EBITDA margin trend explained through the cost structure (material, manufacturing, employee, "
                           "other), PAT movement including exceptional items and tax, and sustainability of margins.",
    "leverage_debt": "Leverage, debt profile & debt servicing (300-420 words): debt composition (term vs working capital, "
                     "instruments, pricing, rating-linked triggers), leverage trend (Debt/EBITDA, TOL/TNW), coverage (ICR, "
                     "DSCR and its basis), covenant compliance, the impact of the proposed facility, and refinancing / "
                     "maturity concentration risk.",
    "working_capital_analysis": "Liquidity & working capital analysis (250-380 words): current ratio and its trend, "
                                "inventory/debtor/creditor days and cash conversion cycle with drivers, working-capital "
                                "funding (bank lines vs internal accruals), operating and free cash flow track record, "
                                "and liquidity buffers (cash). Note the approximate classification of current items.",
    "interim_performance": "Interim performance (150-250 words): latest quarter vs same quarter last year and vs previous "
                           "quarter — sales, EBITDA margin, PAT, other income / exceptional items — and whether the run-rate "
                           "supports the annual projections.",
    "facility_assessment": "Assessment of the facility (200-320 words): for a term loan — repayment capacity from the "
                           "year-wise DSCR table, cushion over 1.25x, the sensitivity results and the break-point risks; "
                           "for working capital — MPBF / drawing-power logic and headroom; for a letter of credit or guarantee — "
                           "the devolvement / invocation risk and the underlying trade cycle. State what the figures "
                           "support and what would break them.",
    "banking_arrangement": "Banking arrangement commentary (150-250 words): external ratings and what they imply, the "
                           "borrowing mix (term vs working capital, secured vs unsecured, domestic vs foreign currency), "
                           "existing lenders (RM inputs only, else [RM to provide]), account conduct and CIBIL/CRILC status "
                           "(RM inputs only, else [RM to provide]) and system exposure after the proposal.",
    "contingent_rpt": "Commentary (200-300 words): size of contingent liabilities relative to net worth and the nature of the "
                      "material items, related-party exposures (guarantees/loans to group entities) and their risk, and the "
                      "auditor's observations (opinion, key audit matters, CARO remarks) with their credit implication.",
    "peer_comparison": "Peer comparison (120-200 words) using only the peer table figures: scale, growth, profitability "
                       "(ROCE, PAT margin) and the borrower's relative position. Do not discuss valuation.",
    "due_diligence": "Adverse information summary (80-150 words): what the web research found on litigation, regulatory "
                     "action, defaults or governance (only verified items), and which checks remain pending with the RM.",
    "risk_summary": "Key risks & mitigants. Output ONLY a markdown table with header | Key risk | Mitigant | and 6-8 rows. "
                    "Each risk: bold title + 1-2 sentences with figures. Each mitigant: specific, grounded in the data or "
                    "a covenant/condition — never generic.",
    "recommendation": "Rationale for the computed credit stance (250-380 words). Do not write the recommendation itself. "
                      "Start with '**Concerns:**' in 3-5 bullets — every High risk flag, and any stress case that breaches a "
                      "benchmark, each with the condition that would address it; then '**Strengths:**' in 3-5 bullets; then "
                      "'**Conditions precedent:**' as bullets and '**Pre-disbursement information pending:**' as bullets "
                      "drawn from the [RM to provide] items. Do not write the covenant tables (they are appended).",
    "executive_summary": "Executive summary (280-380 words): the proposal; the borrower and group in two sentences; the "
                         "financial profile with the key figures (sales, EBITDA margin, PAT, net worth, Debt/EBITDA, DSCR); "
                         "external rating; top 3 risks and top 3 strengths as bullets. Do not write a recommendation line.",
}

# Section instructions that name corporate measures, rewritten for a lender or insurer.
FI_PROMPTS: Dict[str, str] = {
    "financial_analysis": "Overall financial commentary (200-300 words): growth, earnings, capital and funding over the years shown, and the "
                          "key takeaway for this proposal. Do not repeat the table.",
    "sales_profitability": "Income and earnings analysis (250-350 words): growth in revenue and in income net of interest, interest expense as a "
                           "share of revenue, ROA and ROE trend, quarter trend, and what sustains earnings.",
    "leverage_debt": "Capital, gearing and funding (250-350 words): borrowings (and deposits) against net worth and its trend, cost of funds, "
                     "funding mix from the annual report data, what is known and not known about capital adequacy, and the effect of the proposal.",
    "working_capital_analysis": "Asset quality and liquidity (200-300 words): reported gross and net NPA if given and their trend, loan growth against "
                                "capital growth, and the maturity and liquidity data the RM must obtain.",
    "facility_assessment": "Assessment of the facility (180-280 words): how a lender or insurer of this kind repays (collections, refinancing, capital), "
                           "what the available figures support, the refinancing risk, and the tests that must be completed first.",
    "executive_summary": "Executive summary (250-350 words): the proposal; the borrower and group in two sentences; the financial profile with the key "
                         "figures (income, PAT, net worth, borrowings, gearing, ROA, ROE); external rating; top 3 risks and top 3 strengths as "
                         "bullets. Do not write a recommendation line.",
}

_DELIM = "###SECTION:"


def _parse(raw: str, keys: List[str]) -> Dict[str, str]:
    parts = re.split(r"###SECTION:(\w+)###", raw or "")
    out = {}
    for i in range(1, len(parts) - 1, 2):
        k, body = parts[i].strip(), parts[i + 1].strip()
        if k in keys and body:
            out[k] = body
    return out


def strip_instructions(text: str, instruction: str) -> str:
    """Remove the section's own instruction when the model repeats it above its answer."""
    words = [re.escape(w) for w in re.sub(r"[*#`]", " ", instruction).split()]
    text = re.sub(r"[*#`\s]*" + r"[*#`\s]+".join(words) + r"[*`]*", "\n\n", text or "", flags=re.I)
    # Shortened echoes still carry the word limit: "Liquidity analysis (250-380 words): ..."
    return re.sub(r"(?m)^[^\n.]{0,120}\(\d{2,3}\s?[-\u2013]\s?\d{2,3} words\b[^\n]*$", "", text).strip()


def _draft(llm, context: str, company: str, keys: List[str], prompts: Dict[str, str] = PROMPTS, rules: str = RULES) -> Dict[str, str]:
    spec = "\n".join(f"{_DELIM}{k}###\n{prompts[k]}" for k in keys)
    prompt = (f"{context}\n\n---\nYou are a senior credit analyst at an Indian bank writing the Credit Appraisal "
              f"Memorandum for \"{company}\". Write each section below; start each with its delimiter exactly as shown.\n\n"
              f"{spec}\n\n{rules}")
    out = _parse(llm(prompt), keys)
    missing = [k for k in keys if k not in out]
    for k in missing:  # one retry per missing section, singly
        single = _parse(llm(f"{context}\n\n---\nWrite only this section for \"{company}\":\n{_DELIM}{k}###\n"
                            f"{prompts[k]}\n\n{rules}"), [k])
        out.update(single)
    return {k: strip_instructions(v, prompts[k]) for k, v in out.items()}


# ── assembly ─────────────────────────────────────────────────────────────────

def compose(ctx: Dict[str, Any], prose: Dict[str, str]) -> Dict[str, str]:
    """Final markdown per section: deterministic parts around the LLM prose."""
    P = lambda k: prose.get(k, "")  # noqa: E731
    cm, ar = ctx["cma"], ctx["ar"]
    basis_src = src(f"Screener.in {cm['basis'].lower()} statements; CreditGuard computations. Verify against audited accounts.")
    ar_src = src(f"Annual report {ar.get('fiscal_year') or ''} (BSE filing){', pages ' + ', '.join(str(p) for p in sorted({p for v in (ar.get('pages_used') or {}).values() for p in v})[:12]) if ar.get('pages_used') else ''}.") if ar.get("topics") else ""
    g = ctx.get("group") or {}
    org_note = ("_Structure confirmed by the RM._" if g.get("verified") else
                "_Auto-extracted from the annual report (Form AOC-1); **RM to verify** in the Data Room before sanction._")
    is_wc = cm["facility"]["is_wc"]
    s = {
        "executive_summary": [snapshot_table(ctx), decision_mod.decision_md(ctx["decision"], detail=False), P("executive_summary")],
        "proposed_structure": ["**Facility terms**", facility_table(ctx), "**Current proposal**", P("proposed_structure")],
        "business_profile": [P("business_profile"),
                             ("**Segment / business-wise performance (annual report)**\n\n" + segment_table(ctx)) if segment_table(ctx) else "",
                             ("**Top customers (RM)**\n\n" + counterparties_table(_rm(ctx["rm"], "customers"), "customers")) if _rm(ctx["rm"], "customers") else
                             "**Top customers:** [RM to provide: top 10 customers with share of sales]",
                             ("**Top suppliers (RM)**\n\n" + counterparties_table(_rm(ctx["rm"], "suppliers"), "suppliers")) if _rm(ctx["rm"], "suppliers") else
                             "**Top suppliers:** [RM to provide: top 10 suppliers with share of purchases]", ar_src],
        "group_organogram": [og.md_block(g) if g.get("entities") else "_Group structure not available — upload an organogram or enter the structure in the Data Room._",
                             org_note if g.get("entities") else "", P("group_organogram"),
                             ("**Group entities**\n\n" + entity_table(ctx)) if g.get("entities") else "",
                             ("**Borrower entity — standalone headline financials**\n\n" + standalone_table(ctx)) if standalone_table(ctx) else "",
                             ar_src],
        "promoter_background": ["**Shareholding pattern (quarterly)**", shareholding_table(ctx),
                                ("**Board of directors**\n\n" + board_table(ctx)) if board_table(ctx) else "**Board of directors:** [RM to provide]",
                                "**Management evaluation**", P("promoter_background"),
                                "**Regulatory checks on directors**", regulatory_checks_table(ctx)],
        "industry_analysis": [P("industry_analysis"), ar_src],
        "financial_analysis": ["**Basis and key assumptions**", assumptions_md(ctx),
                               f"**Summary financials — {cm['basis']} (₹ Cr)**", spread_table(ctx),
                               "**Parameter assessment**", assessment_table(ctx),
                               format_scorecard_md(ctx["scorecard"]) if ctx.get("scorecard") else "",
                               "**Commentary**", P("financial_analysis"), basis_src],
        "sales_profitability": [rating_line(ctx, "sales", "Sales"), rating_line(ctx, "profitability", "Profitability"),
                                "**Cost structure (% of sales)**", cost_table(ctx), P("sales_profitability"), basis_src],
        "leverage_debt": [rating_line(ctx, "leverage", "Leverage & debt servicing"), "**Debt profile and coverage**", debt_table(ctx),
                          ("**Borrowing instruments (annual report)**\n\n" + instruments_table(ctx)) if instruments_table(ctx) else "",
                          "**Financial covenant testing (latest year)**", covenant_test_table(ctx), P("leverage_debt"), basis_src],
        "working_capital_analysis": [rating_line(ctx, "liquidity", "Liquidity"), "**Current assets, liabilities and holding levels**",
                                     liquidity_table(ctx), "**Cash flow**", cashflow_table(ctx), P("working_capital_analysis"),
                                     src("Screener.in schedules; current items are approximate (Screener classification).")],
        "interim_performance": [quarter_table(ctx), P("interim_performance"), src("Screener.in quarterly results.")],
        "facility_assessment": [("**Working-capital assessment (MPBF)**\n\n" + mpbf_table(ctx)) if is_wc else
                                "**Repayment schedule and debt-service coverage (projected)**\n\n" + repayment_table(ctx),
                                "**Sensitivity analysis**", sensitivity_table(ctx), P("facility_assessment")],
        "banking_arrangement": [("**External credit ratings (annual report)**\n\n" + ratings_table(ctx)) if ratings_table(ctx) else
                                "**External credit ratings:** [RM to provide]", "**Existing banking arrangement**", lenders_table(ctx),
                                P("banking_arrangement")],
        "contingent_rpt": [("**Contingent liabilities**\n\n" + contingent_table(ctx)) if contingent_table(ctx) else "**Contingent liabilities:** [RM to provide]",
                           ("**Related-party transactions (largest)**\n\n" + rpt_table(ctx)) if rpt_table(ctx) else "",
                           ("**Statutory auditor's observations**\n\n" + auditor_md(ctx)) if auditor_md(ctx) else "",
                           "**Commentary**", P("contingent_rpt"), ar_src],
        "peer_comparison": [peer_table(ctx["fin"]) or "_Peer data not available — add listed peers in the Data Room._", peer_basis_note(ctx),
                            src("Screener.in peer comparison, latest reported quarter (Screener's default basis for each company; "
                                "may differ from the consolidated spread used elsewhere)."), P("peer_comparison")],
        "due_diligence": [due_diligence_table(ctx), "**Adverse information**", P("due_diligence")],
        "risk_summary": [P("risk_summary")],
        "recommendation": [decision_mod.decision_md(ctx["decision"]), P("recommendation"), "**Financial covenants**", financial_covenants_table(),
                           "**General covenants**", general_covenants_table(ctx)],
        "ews_checklist": [format_ews_checklist_md()],
        "reference_check": [reference_md(ctx)],
        "information_required": [info_required_md(ctx)],
    }
    if cm.get("fi"):
        table_md = fi_table(ctx)
        s.update({
            "financial_analysis": ["**Basis**", assumptions_md(ctx), f"**Summary financials — {cm['basis']}**", table_md,
                                   format_scorecard_md(ctx["scorecard"]), "**Commentary**", P("financial_analysis"), basis_src],
            "sales_profitability": ["**Income and earnings**", P("sales_profitability"), basis_src],
            "leverage_debt": ["**Prudential tests**", fi_tests_table(ctx),
                              ("**Borrowing instruments (annual report)**\n\n" + instruments_table(ctx)) if instruments_table(ctx) else "",
                              P("leverage_debt"), basis_src],
            "working_capital_analysis": ["**Asset quality and liquidity**", P("working_capital_analysis"), basis_src],
            "facility_assessment": [f"_Debt-service projections and stress cases are not computed for {_a(fi_label(ctx))}._", P("facility_assessment")],
        })
        rec = s["recommendation"]
        rec[rec.index(financial_covenants_table())] = fi_tests_table(ctx)
    return {k: to_crore_text("\n\n".join(x for x in parts if x and str(x).strip())) for k, parts in s.items()}


def summary(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Headline figures, provenance and open items for the case workspace UI.
    Same numbers as the memo (one source: cma.py)."""
    cm, ar, deep = ctx["cma"], ctx["ar"], ctx["deep"] or {}
    a = (cm.get("actuals") or [{}])[-1]
    asmt = cm.get("assessment") or {}
    sc = ctx.get("scorecard") or {}
    margins = [x["ebitda_margin"] for x in cma_mod.recent(cm.get("actuals") or []) if x.get("ebitda_margin") is not None]
    sources = []
    if deep.get("years"):
        sources.append({"label": f"Screener.in — {cm['basis'].lower()} statements, {len(deep['years'])} years"
                                 + (f" + {len(((deep.get('quarters') or {}).get('periods') or [])[-5:])} quarters" if deep.get('quarters') else ""),
                        "url": deep.get("url")})
    if ar.get("topics"):
        pages = sorted({p for v in (ar.get("pages_used") or {}).values() for p in v})
        sources.append({"label": f"Annual report {ar.get('fiscal_year') or ''} (BSE filing)"
                                 + (f" — pp. {', '.join(str(p) for p in pages[:8])}" if pages else ""),
                        "url": ar.get("source_url")})
    if ctx.get("research"):
        sources.append({"label": "Web research brief", "url": None})
    if ctx["fin"].get("peers"):
        sources.append({"label": "Screener.in peer comparison (latest quarter)", "url": None})
    return {
        "basis": cm["basis"],
        "year": _fy(a.get("year")),
        "metrics": {k: a.get(k) for k in ("sales", "sales_growth", "ebitda_margin", "pat", "net_worth", "total_debt",
                                          "debt_ebitda", "tol_tnw", "dscr", "icr", "current_ratio")},
        "ebitda_margin_avg3": round(sum(margins) / len(margins), 1) if margins and not cm.get("fi") else None,
        "ebitda_margin_avg_label": cma_mod.avg_label(cm["actuals"]).replace("average", "avg") if margins and not cm.get("fi") else None,
        "rating": rating_summary(ar) or None,
        "grade": sc.get("grade") if sc.get("rated") else None,
        "grade_score": sc.get("score") if sc.get("rated") else None,
        "assessment": {k: v.get("rating") for k, v in asmt.items()},
        "facility": cm["facility"],
        "sources": sources,
        "group_entities": len((ctx.get("group") or {}).get("entities") or []),
        "group_verified": bool((ctx.get("group") or {}).get("verified")),
        "fi": {"kind": cm["fi"], "label": fi_label(ctx), **{k: a.get(k) for k in ("roa", "roe", "gearing")},
               "nnpa": (cm.get("fi_quality") or {}).get("nnpa")} if cm.get("fi") else None,
        "entity": ctx["entity"],
        "decision": ctx["decision"],
        "grade_caps": sc.get("caps") or [],
    }


def build_ctx(financials: Dict[str, Any], company: str, research: str, rm: Dict[str, Any],
              ar: Dict[str, Any], group: Dict[str, Any], sector: str = "") -> Dict[str, Any]:
    deep = financials.get("deep") or {}
    cm = cma_mod.build(deep, financials.get("facility") or {}, rm)
    ratios = cma_mod.ratios_view(cm)
    ci = financials.get("company_info") or {}
    ctx = {
        "company": company, "sector": sector or ci.get("industry"), "fin": financials, "deep": deep,
        "cma": cm, "ratios": ratios, "rm": rm or {}, "ar": renormalise(ar), "group": group or {},
        "research": research or "", "about": ci.get("about"), "key_points": ci.get("key_points") or [],
        "entity": source_entity(company, financials),
    }
    if cm.get("fi"):
        cm["fi_quality"] = fi_quality(deep)
    ctx["flags"] = case_flags(cm, ratios)
    if ctx["entity"]["status"] == "mismatch":
        sc = {"grade": "Unrated", "band": "Unrated", "score": None, "rated": False, "factors": [],
              "note": f"Not rated: the financial statements belong to {ctx['entity']['listed_name']}, not {company}."}
    elif cm.get("fi"):
        sc = {"grade": "Unrated", "band": "Unrated", "score": None, "rated": False, "factors": [],
              "note": f"Not rated: the grade model covers trading and manufacturing companies, not {_a(fi_label(ctx))}."}
    else:
        sc = apply_caps(compute_scorecard(financials, ratios), cm, ctx["flags"])
    ctx["scorecard"] = sc
    ctx["grade"] = (f"{sc['grade']} (score {sc['score']}/100"
                    + (f"; limited from {sc['uncapped_grade']}" if sc.get("caps") else "") + ")") if sc.get("rated") else "Unrated"
    open_items = sum(1 for pri, _i, _w in info_requests(ctx) if pri == "Before sanction")
    ctx["decision"] = decision_mod.assess(cm, ctx["flags"], sc, ctx["entity"], open_items, company)
    return ctx


def case_flags(cm: Dict[str, Any], ratios: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Latest-year ratio flags plus multi-year and projected ones, most severe first."""
    a = cm.get("actuals") or []
    run = a[max((i for i in range(1, len(a)) if not cma_mod.consecutive(a[i - 1]["year"], a[i]["year"])), default=0):]
    legacy = {"profit_loss": {"revenue": [x["sales"] for x in run], "pat": [x["pat"] for x in run]}}
    flags = generate_risk_flags(ratios, legacy)
    liq = (cm.get("assessment") or {}).get("liquidity") or {}
    if liq.get("structural"):
        for f in flags:
            if f["ratio_key"] == "current_ratio":  # agree with the liquidity rating shown beside it
                f.update(severity="low", title="Structural Low Current Ratio",
                         description=f"Current ratio of {f['value']:.2f}x is below 1.0x because suppliers fund working capital "
                                     "(negative cash-conversion cycle); operating cash flow is positive in each of the last 3 years.")
    flags += trend_flags(cm)
    return sorted(flags, key=lambda f: {"high": 0, "medium": 1, "low": 2}.get(f["severity"], 3))


def _alternates(cm: Dict[str, Any]) -> Dict[str, list]:
    rows = _years(cm)
    pick = lambda k: [r.get(k) for r in rows if r.get(k) is not None]  # noqa: E731
    alt = {"dscr": pick("dscr") + [s["dscr"] for s in cm.get("sensitivity") or [] if s.get("dscr") is not None],
           "debt_equity": pick("debt_equity"), "interest_coverage": pick("icr") +
           [s["icr"] for s in cm.get("sensitivity") or [] if s.get("icr") is not None],
           "current_ratio": pick("current_ratio"), "net_margin": pick("pat_margin"),
           "ebitda_margin": pick("ebitda_margin"), "roce": pick("roce")}
    return alt


def generate(financials: Dict[str, Any], company: str, research: str = "", rm: Dict[str, Any] = None,
             ar: Dict[str, Any] = None, group: Dict[str, Any] = None, llm=None, sector: str = "",
             only: Optional[Union[str, List[str]]] = None) -> Dict[str, Any]:
    """All sections, or just `only` (one key or a list — used to redraft sections that
    failed). Returns {key: section dict}; a full run adds _risk_flags / _summary etc."""
    ctx = build_ctx(financials, company, research, rm or {}, ar or {}, group or {}, sector)
    context = build_context(ctx)
    llm_keys = [k for k, _t, uses in SECTIONS if uses and k != "executive_summary"]
    only_keys = [only] if isinstance(only, str) else list(only or [])
    only_keys = [k for k in only_keys if k in TITLES]
    if only and not only_keys:
        return {}
    if only_keys:
        llm_keys = [k for k in llm_keys if k in only_keys]
    fi = ctx["cma"].get("fi")
    style = ({**PROMPTS, **FI_PROMPTS}, RULES + fi_rules(ctx)) if fi else (PROMPTS, RULES)
    groups = [llm_keys[i:i + 3] for i in range(0, len(llm_keys), 3)]
    prose: Dict[str, str] = {}
    if groups and llm:
        with ThreadPoolExecutor(max_workers=min(6, len(groups))) as pool:
            futs = [pool.submit(_draft, llm, context, company, g, *style) for g in groups]
            for f in as_completed(futs):
                try:
                    prose.update(f.result())
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[CAMv2] batch failed: {e}")
    if llm and (not only_keys or "executive_summary" in only_keys):
        digest = "\n\n".join(f"[{k}]\n{prose.get(k, '')[:700]}" for k in ("financial_analysis", "leverage_debt",
                                                                          "facility_assessment", "risk_summary", "recommendation"))
        prose.update(_draft(llm, context + "\n\n--- SECTION DRAFTS ---\n" + digest, company, ["executive_summary"], *style))

    def tidy(text: str) -> str:
        text = scrub_assurances(strip_rupee_restatements(to_crore_text(text)),
                                bool(_rm(ctx["rm"], "conduct", "account_conduct"))).replace("![RM", "[RM").replace("₹-", "-₹").replace("₹Nil Cr", "Nil")
        return re.sub(r"`(\[RM to provide[^`\]]*\])`", r"\1", text)  # models quote it as code

    # Tidied before the checks: they must read the text the memo will show. A loan written in lakhs was
    # converted to crore afterwards, and so never tested.
    prose = {k: tidy(decision_mod.strip_verdicts(v)) for k, v in prose.items()}
    composed = compose(ctx, prose)
    evidence = context + "\n" + to_crore_text(context) + "\n" + "\n".join(compose(ctx, {}).values())  # everything shown or given, minus the prose
    fac_cr = ctx["cma"]["facility"]["amount_cr"]
    last = (ctx["cma"].get("actuals") or [{}])[-1]
    # Matched as specific amounts: tracing alone would pass a mis-scaled "₹100 Cr" on any "100" in the data.
    known = [abs(v) for v in [*(ctx["cma"].get("mpbf") or {}).values(), *(last.get(k) for k in ("total_debt", "st_debt", "term_debt", "net_worth", "sales", "pat")),
             *(r.get(k) for r in [ctx["cma"].get("projections", {}).get("assumptions") or {}, *((ctx["cma"].get("projections") or {}).get("rows") or [])]
               for k in ("existing_principal_pa_cr", "cash_accruals", "total_debt", "term_debt"))]
             if isinstance(v, (int, float))]
    out: Dict[str, Any] = {}
    keys = [k for k, _t, _u in SECTIONS if not only_keys or k in only_keys]
    for k in keys:
        content = tidy(composed.get(k, ""))
        conf, reason = CONFIDENCE.get(k, ("medium", ""))
        uses_llm = next((u for kk, _t, u in SECTIONS if kk == k), False)
        if uses_llm and llm and not prose.get(k):
            conf, reason = "low", "Commentary could not be drafted — regenerate this section"
        # This CAM discusses the company's own limits and repayments at length; only
        # amounts in a sentence about the PROPOSED facility can be mis-scaled copies.
        issues = [i for i in (audit_facility_amounts(prose.get(k, ""), fac_cr) if uses_llm else [])
                  if re.search(r"propos|this facility|the facility|this loan|the loan", i.get("excerpt", ""), re.I)
                  and not re.search(r"existing|sanctioned|limit|total|system|aggregate|consolidated|"
                                    r"capex|capital expenditure|plant|manufactur|factory|capacity|acqui|invest",
                                    i.get("excerpt", ""), re.I)]
        # Reported beside the memo, not inside it: the committee copy used to carry notes such as
        # "cites ₹311 Cr in connection with the facility" about the MPBF headroom.
        fc = grounding.check({k: prose.get(k, "")}, evidence) if uses_llm else {"checked": 0, "traced": 0, "untraced": []}
        fc["claims"] = claims.check({k: prose.get(k, "")}, ctx) if uses_llm else []
        listed = {i["figure"] for i in fc["untraced"]}
        loan_claimed = any(c["kind"] == "amount" for c in fc["claims"])
        for i in [] if loan_claimed else issues:
            fig = f"₹{i['stated_cr']:,.2f} Cr"
            if any(abs(i["stated_cr"] - v) <= max(0.5, 0.005 * v) for v in known) or fig in listed:
                continue  # MPBF headroom, existing borrowings: real figures, not a mis-scaled facility
            fc["untraced"].append({"section": k, "figure": fig, "excerpt": i["excerpt"][:220]})
        out[k] = {"content": content, "title": TITLES[k], "ai_generated": uses_llm, "confidence": conf,
                  "confidence_reason": reason, "drafted": bool(prose.get(k)) or not uses_llm, "figure_check": fc}
    if not only_keys:
        # Peer and industry text quote other companies' ratios (e.g. a peer's ROCE), and the interim
        # section quotes a quarter's margin: neither is the full-year figure this compares with.
        combined = "\n".join(v for k, v in prose.items() if k not in ("peer_comparison", "industry_analysis", "interim_performance"))
        mism = audit_memo_figures(combined, ctx["ratios"], _alternates(ctx["cma"]))
        out["_risk_flags"] = ctx["flags"]
        out["_credit_rating"] = ctx.get("scorecard") or {}
        out["_info_requests"] = [{"priority": p, "item": i, "why": w} for p, i, w in info_requests(ctx)]
        out["_section_order"] = [{"key": k, "title": t} for k, t, _u in SECTIONS]
        checks = [v["figure_check"] for k, v in out.items() if not k.startswith("_")]
        out["_summary"] = {**summary(ctx), "figure_check": {
            "checked": sum(c["checked"] for c in checks),
            # Per section, so redrafting one section can update the total.
            "checked_by": {k: v["figure_check"]["checked"] for k, v in out.items() if not k.startswith("_")},
            "untraced": [i for c in checks for i in c["untraced"]],
            "claims": [i for c in checks for i in c["claims"]],
            "mismatched": [{"ratio": m["label"].upper(), "stated": m["stated"], "computed": m["computed"]} for m in mism]}}
    return out
