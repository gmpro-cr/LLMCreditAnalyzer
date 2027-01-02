"""Deterministic credit stance for the CAM. No LLM, no I/O.

The drafting prompt used to order the model to write "Approve, subject to the
conditions below" while any RM input was pending, so every borrower, however
weak, was recommended for approval. The stance now follows from the computed
figures; the model explains it and never sets it. The sanction decision itself
stays with the credit officer.
"""
import re
from typing import Any, Dict, List

from cma import FI_LABEL, missing_years
from finance_utils import as_number

STANCES = ("supportable", "refer", "not_supported", "withheld")
MIN_DSCR = 1.25


def assess(cm: Dict[str, Any], flags: List[Dict[str, Any]], scorecard: Dict[str, Any],
           entity: Dict[str, Any], open_items: int, company: str = "") -> Dict[str, Any]:
    """{stance, headline, reasons, watch, open_items}. `reasons` drove the stance;
    `watch` are points that did not, but that the committee should see."""
    act = cm.get("actuals") or []
    last = act[-1] if act else {}
    fac = cm.get("facility") or {}
    proj = [r["dscr"] for r in (cm.get("projections") or {}).get("rows") or [] if r.get("dscr") is not None]
    low = min(proj) if proj else None
    fi = cm.get("fi")
    knock: List[str] = []
    refer: List[str] = []
    watch: List[str] = []

    if entity.get("status") == "unverified" and entity.get("ticker"):
        refer.append(f"The accounts are those listed as {entity['ticker']}, not yet confirmed to be {company or 'the borrower'}")
    elif entity.get("status") == "partial":
        refer.append(f"The accounts are those of {entity.get('listed_name')}; confirm this is {company or 'the borrower'}")
    nw, pat = as_number(last.get("net_worth")), as_number(last.get("pat"))
    if nw is not None and nw <= 0:
        knock.append(f"Net worth is {'negative' if nw < 0 else 'nil'} ({'-' if nw < 0 else ''}₹{abs(nw):,.0f} Cr)")
    liquid = (as_number(last.get("cash")) or 0) + (as_number(last.get("investments")) or 0)
    owed = (as_number(last.get("total_debt")) or 0) + (fac.get("funded_cr") or 0)
    # Consolidated only: a standalone balance sheet's investments are mostly stakes in subsidiaries.
    cash_rich = cm.get("basis") == "Consolidated" and (nw or 0) > 0 and liquid > owed
    if low is not None and low < 1.0 and cash_rich:
        refer.append(f"Projected DSCR falls to {low:.2f}x, but cash and investments of ₹{liquid:,.0f} Cr exceed total debt including "
                     f"the proposal (₹{owed:,.0f} Cr): confirm they are liquid and unencumbered")
    elif low is not None and low < 1.0:
        knock.append(f"Projected DSCR falls to {low:.2f}x: cash accruals do not cover debt service")
    elif low is not None and low < MIN_DSCR:
        refer.append(f"Projected DSCR falls to {low:.2f}x, below the {MIN_DSCR:.2f}x benchmark")
    if pat is not None and pat < 0:
        refer.append(f"Net loss of ₹{abs(pat):,.0f} Cr in the latest year")
    for key, label, cap in (("debt_ebitda", "Total debt/EBITDA", 3.5), ("tol_tnw", "TOL/TNW", 3.0), ("debt_equity", "Debt/Equity", 2.0)):
        v = as_number(last.get(key))
        if v is not None and v > cap:
            refer.append(f"{label} of {v:.2f}x exceeds {cap:.2f}x")
    ebitda = as_number(last.get("ebitda"))
    if ebitda is not None and ebitda <= 0:
        knock.append("EBITDA is negative or nil")
    if fi:
        refer.append(f"The borrower is a lender or insurer ({FI_LABEL[fi]}): the debt-service and working-capital tests do not apply. It needs a "
                     + ("solvency and claims" if fi == "insurer" else "capital adequacy, asset-quality and asset-liability") + " assessment")
        q = ((cm.get("fi_quality") or {}).get("nnpa"))
        if q is not None and q > 3:
            refer.append(f"Net NPA of {q:.2f}% exceeds 3%")
    if not fi and act and last.get("current_ratio") is None:
        refer.append("Liquidity could not be assessed: current assets and liabilities are not in the source data")
    for key, label in (("sales", "Sales"), ("profitability", "Profitability"), ("leverage", "Leverage & debt servicing"), ("liquidity", "Liquidity")):
        a = (cm.get("assessment") or {}).get(key) or {}
        if a.get("rating") == "Weak":
            refer.append(f"{label} assessed as Weak: {a.get('basis', '')}")
    head = (cm.get("mpbf") or {}).get("headroom")
    if fac.get("is_wc") and not fac.get("is_nfb") and head is not None and head < 0:
        refer.append(f"Working-capital borrowings would exceed MPBF by ₹{abs(head):,.0f} Cr")
    high = [f["title"] for f in flags if f.get("severity") == "high"]
    if len(high) >= 2:
        refer.append("High-severity risk flags: " + ", ".join(high))
    elif high:
        watch.append(f"High-severity risk flag: {high[0]}")
    stressed = [s for s in (cm.get("sensitivity") or [])[1:] if s.get("dscr") is not None and s["dscr"] < MIN_DSCR]
    if stressed and not (low is not None and low < MIN_DSCR):
        worst = min(stressed, key=lambda s: s["dscr"])
        watch.append(f"DSCR falls below {MIN_DSCR:.2f}x in {len(stressed)} of {len(cm['sensitivity']) - 1} stress cases "
                     f"(lowest {worst['dscr']:.2f}x: {worst['scenario']})")

    gone = missing_years(act)
    if gone:
        watch.append(f"{' and '.join(gone)} {'is' if len(gone) == 1 else 'are'} missing from the accounts used: growth rates and averages skip "
                     "it. Obtain the audited accounts for that period")
    pending = f" {open_items} pre-sanction item{'s are' if open_items != 1 else ' is'} still open." if open_items else ""
    if entity.get("status") == "mismatch":
        stance = "withheld"
        reasons = [f"The financial statements belong to {entity.get('listed_name')}, not {company or 'the borrower'}"]
        headline = (f"No recommendation: the financial statements are those of {entity.get('listed_name')}, not "
                    f"{company or 'the borrower'}. Load the borrower's own accounts and regenerate.")
        watch = []
    elif not act:
        stance, reasons = "withheld", ["No financial statements"]
        headline = "No recommendation: there are no financial statements to assess."
    elif knock:
        stance, reasons = "not_supported", knock + refer
        headline = f"The figures do not support the proposal as structured.{pending}"
    elif refer:
        stance, reasons = "refer", refer
        headline = f"Refer to the credit officer: the points listed need resolving before the proposal can be supported.{pending}"
    else:
        stance, reasons = "supportable", []
        headline = f"The figures support the proposal, subject to the conditions in this memorandum.{pending}"
    return {"stance": stance, "headline": headline, "reasons": reasons, "watch": watch, "open_items": open_items}


def decision_md(d: Dict[str, Any], detail: bool = True) -> str:
    """Memo block. The basis is listed only where `detail` is wanted."""
    label = "" if d["stance"] == "withheld" else "Recommendation: "  # that headline opens "No recommendation:"
    out = [f"**{label}{d['headline']}**"]
    if detail and d["reasons"] and d["stance"] != "withheld":
        out += ["Reasons:", "\n".join(f"- {r}" for r in d["reasons"])]
    if detail and d["watch"]:
        out += ["Points to watch:", "\n".join(f"- {w}" for w in d["watch"])]
    if detail:
        out.append("_Derived from the computed figures. The sanction decision rests with the credit officer._")
    return "\n\n".join(out)


# A line that IS a verdict ("**Approve, subject to ...**", "Recommendation: Decline"),
# not one that merely mentions approval ("Approved limits stand at ...").
_VERDICT = re.compile(
    r"^[\s*_#>-]*(?:(?:the\s+)?(?:final\s+)?(?:recommendation|decision)\s*[:\-–—]\s*[*_\s]*)?"
    r"(?:approve|decline|reject|recommended\s+for\s+(?:approval|sanction)|(?:we\s+)?recommend\s+(?:approval|sanction))\b(?!\w)", re.I)
_LABELLED = re.compile(r"^[\s*_#>-]*(?:final\s+)?(?:recommendation|decision)\s*[:\-–—]", re.I)


def strip_verdicts(text: str) -> str:
    """Remove verdict lines the model wrote anyway; ours is the only one in the memo."""
    kept = [ln for ln in (text or "").split("\n") if not (_VERDICT.match(ln) or _LABELLED.match(ln))]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
