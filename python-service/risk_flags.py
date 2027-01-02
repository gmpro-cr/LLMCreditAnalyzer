"""
Risk Flag Engine — automatically identifies credit risk signals from financial ratios.
Returns a list of risk flags with severity (high/medium/low) and evidence.
"""
from typing import Dict, List, Any

from cma import recent


RATIO_RISK_RULES = [
    # (ratio_key, operator, threshold, severity, title, description_template)
    ("current_ratio",       "lt", 1.0,  "high",   "Low Liquidity",
     "Current ratio of {val:.2f}x is below 1.0x, indicating insufficient current assets to cover short-term liabilities."),
    ("current_ratio",       "lt", 1.33, "medium", "Tight Liquidity",
     "Current ratio of {val:.2f}x is below the standard banking threshold of 1.33x."),
    ("debt_equity",         "gt", 3.0,  "high",   "High Leverage",
     "Debt/Equity ratio of {val:.2f}x is significantly elevated, indicating over-reliance on debt financing."),
    ("debt_equity",         "gt", 2.0,  "medium", "Elevated Leverage",
     "Debt/Equity ratio of {val:.2f}x is above the comfortable 2.0x threshold."),
    ("tol_tnw",             "gt", 4.0,  "high",   "High TOL/TNW",
     "TOL/TNW of {val:.2f}x is elevated, suggesting high total outside liabilities relative to net worth."),
    ("interest_coverage",   "lt", 1.5,  "high",   "Weak Interest Coverage",
     "Interest coverage of {val:.2f}x is critically low — EBITDA barely covers interest obligations."),
    ("interest_coverage",   "lt", 2.5,  "medium", "Thin Interest Coverage",
     "Interest coverage of {val:.2f}x is below the comfortable 2.5x benchmark."),
    ("dscr",                "lt", 1.0,  "high",   "DSCR Below 1.0x",
     "DSCR of {val:.2f}x is below 1.0x — the borrower cannot service debt from operating cash flows."),
    ("dscr",                "lt", 1.25, "medium", "Tight DSCR",
     "DSCR of {val:.2f}x is below the standard 1.25x benchmark, leaving limited debt-service headroom."),
    ("ebitda_margin",       "lt", 5.0,  "high",   "Very Low EBITDA Margin",
     "EBITDA margin of {val:.1f}% is critically low, limiting debt-servicing capacity."),
    ("ebitda_margin",       "lt", 10.0, "medium", "Low EBITDA Margin",
     "EBITDA margin of {val:.1f}% is below 10%, typical for stressed sectors."),
    ("net_margin",          "lt", 0.0,  "high",   "Net Loss",
     "The company is reporting a net loss (net margin {val:.1f}%), indicating fundamental profitability concerns."),
    ("debtor_days",         "gt", 120,  "high",   "High Debtor Days",
     "Debtor collection period of {val:.0f} days is very high, indicating receivables stress or liberal credit terms."),
    ("debtor_days",         "gt", 90,   "medium", "Elevated Debtor Days",
     "Debtor days of {val:.0f} days is above 90, warranting review of receivables quality."),
    ("inventory_days",      "gt", 180,  "high",   "High Inventory Days",
     "Inventory holding of {val:.0f} days is very high — risk of obsolescence or demand slowdown."),
    ("inventory_days",      "gt", 90,   "medium", "Elevated Inventory Days",
     "Inventory days of {val:.0f} days is above the sector comfort threshold."),
    ("operating_cycle",     "gt", 180,  "medium", "Long Operating Cycle",
     "Operating cycle of {val:.0f} days is extended, increasing working capital funding requirement."),
]


def _check(val: float, operator: str, threshold: float) -> bool:
    if operator == "lt":  return val < threshold
    if operator == "gt":  return val > threshold
    if operator == "lte": return val <= threshold
    if operator == "gte": return val >= threshold
    return False


def generate_risk_flags(ratios: Dict[str, float], financials: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Analyse financial ratios and return a list of risk flags.
    Each flag: {severity, title, description, ratio_key, value}
    """
    flags: List[Dict[str, Any]] = []
    seen_titles: set = set()
    # Rules are ordered most-severe first per ratio; one flag per ratio, or 180
    # debtor days raised both "High" and "Elevated" Debtor Days.
    seen_keys: set = set()

    for (ratio_key, operator, threshold, severity, title, desc_template) in RATIO_RISK_RULES:
        val = ratios.get(ratio_key)
        if val is None:
            continue
        if _check(val, operator, threshold):
            if title in seen_titles or ratio_key in seen_keys:
                continue
            seen_titles.add(title)
            seen_keys.add(ratio_key)
            flags.append({
                "severity":    severity,
                "title":       title,
                "description": desc_template.format(val=val),
                "ratio_key":   ratio_key,
                "value":       round(val, 3),
            })

    pl = financials.get("profit_loss", {})

    # YoY PAT decline — the biggest credit signal in a falling-profit year was
    # never flagged (Bharat Forge FY26: PAT -38%).
    pat = pl.get("pat", [])
    if isinstance(pat, list) and len(pat) >= 2 and isinstance(pat[-2], (int, float)) \
            and isinstance(pat[-1], (int, float)) and pat[-2] > 0:
        chg = (pat[-1] - pat[-2]) / pat[-2] * 100
        if chg < -10:
            flags.append({
                "severity":    "high" if chg < -25 else "medium",
                "title":       "Profit Decline",
                "description": f"PAT fell {abs(chg):.1f}% YoY — establish whether the drop is exceptional or recurring.",
                "ratio_key":   "pat_growth",
                "value":       round(chg, 1),
            })

    # Check YoY revenue decline (multi-year data)
    revenue = pl.get("revenue", [])
    if isinstance(revenue, list) and len(revenue) >= 2:
        latest = revenue[-1]
        prev   = revenue[-2]
        if prev and prev > 0 and latest is not None:
            growth = (latest - prev) / prev * 100
            if growth < -10:
                flags.append({
                    "severity":    "high",
                    "title":       "Revenue Decline",
                    "description": f"Revenue declined {abs(growth):.1f}% YoY — significant demand or market share concern.",
                    "ratio_key":   "revenue_growth",
                    "value":       round(growth, 1),
                })
            elif growth < 0:
                flags.append({
                    "severity":    "medium",
                    "title":       "Revenue Contraction",
                    "description": f"Revenue contracted {abs(growth):.1f}% YoY.",
                    "ratio_key":   "revenue_growth",
                    "value":       round(growth, 1),
                })

    # Sort: high first, then medium, then low
    order = {"high": 0, "medium": 1, "low": 2}
    flags.sort(key=lambda f: order.get(f["severity"], 3))
    return flags


def _fy(row: Dict[str, Any]) -> str:
    return "FY" + str(row.get("year", ""))[-2:]


def trend_flags(cm: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Signals across years and into the projections, which the latest-year ratio
    rules cannot see. Input: the cma.build() result."""
    act = cm.get("actuals") or []
    out: List[Dict[str, Any]] = []

    def add(severity, title, description, key, value):
        out.append({"severity": severity, "title": title, "description": description,
                    "ratio_key": key, "value": round(value, 2)})

    def series(key, n):
        vals = [a.get(key) for a in act[-n:]]
        # "Each of the last 3 years" must be three years in a row, not three rows either side of a gap.
        return vals if len(vals) == n and all(v is not None for v in vals) and len(recent(act, n)) == n else None

    proj = [(r["dscr"], r["year"]) for r in (cm.get("projections") or {}).get("rows") or [] if r.get("dscr") is not None]
    if proj and min(proj)[0] < 1.25:
        low, year = min(proj)
        add("high", "Projected DSCR Shortfall",
            f"Projected DSCR falls to {low:.2f}x in {year}, against the 1.25x benchmark.", "dscr_projected", low)

    fcf = series("fcf", 3)
    if fcf and all(v < 0 for v in fcf):
        add("medium", "Negative Free Cash Flow",
            f"Free cash flow was negative in each of the last 3 years (₹{abs(sum(fcf)):,.0f} Cr in total over {_fy(act[-3])}–{_fy(act[-1])}): capex is being "
            "funded by borrowings or cash reserves.", "fcf", fcf[-1])

    debt, ebitda = series("total_debt", 2), series("ebitda", 2)
    if debt and ebitda and debt[0] > 0 and ebitda[0] > 0 and (act[-1].get("debt_ebitda") or 0) >= 1:
        dg, eg = debt[1] / debt[0] - 1, ebitda[1] / ebitda[0] - 1
        if dg > 0.4 and dg > eg:
            add("medium", "Rapid Debt Build-up",
                f"Total debt rose {dg * 100:.0f}% in the latest year (₹{debt[0]:,.0f} Cr to ₹{debt[1]:,.0f} Cr) against "
                f"EBITDA growth of {eg * 100:.0f}%.", "debt_growth", dg * 100)

    margins = [a["ebitda_margin"] for a in act if a.get("ebitda_margin") is not None]
    if len(margins) >= 4 and max(margins) - min(margins) >= 8:
        add("medium", "Volatile Margins",
            f"EBITDA margin ranged from {min(margins):.1f}% to {max(margins):.1f}% over {len(margins)} years, so a single "
            "year's margin is a weak guide to repayment capacity.", "margin_range", max(margins) - min(margins))

    days = series("debtor_days", 4)
    if days and days[0] > 0 and days[-1] >= 60 and days[-1] / days[0] >= 1.4:
        add("medium", "Lengthening Debtor Cycle",
            f"Debtor days rose from {days[0]:.0f} to {days[-1]:.0f} in three years: check debtor ageing and disputed or "
            "government receivables.", "debtor_days_trend", days[-1] - days[0])
    return out
