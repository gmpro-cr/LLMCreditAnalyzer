"""Deterministic internal credit-rating scorecard. No LLM, no I/O.

Produces a transparent, rule-based grade (CG-1 best … CG-8 worst) from the
computed ratios, so the rating doesn't depend on LLM prose. Factors with no
data are excluded and the remaining weights are renormalised.
"""
from typing import Dict, Any, List, Optional

from cma import recent
from finance_utils import as_number


def _num(v) -> Optional[float]:
    if isinstance(v, list) and v:
        return as_number(v[-1])
    return as_number(v)


# Each factor: weight + ordered (threshold, points) bands.
# higher_better=True → value >= threshold earns those points (first match wins,
# bands listed high→low). higher_better=False → value <= threshold earns points.
_FACTORS = [
    {"key": "dscr", "label": "DSCR", "weight": 0.25, "higher_better": True,
     "bands": [(2.0, 100), (1.5, 80), (1.25, 60), (1.0, 35), (-1e9, 10)]},
    {"key": "debt_equity", "label": "Debt / Equity", "weight": 0.20, "higher_better": False,
     "bands": [(0.5, 100), (1.0, 85), (2.0, 65), (3.0, 40), (1e9, 15)]},
    {"key": "interest_coverage", "label": "Interest Coverage", "weight": 0.15, "higher_better": True,
     "bands": [(4.0, 100), (2.5, 80), (1.5, 55), (1.0, 30), (-1e9, 10)]},
    {"key": "current_ratio", "label": "Current Ratio", "weight": 0.15, "higher_better": True,
     "bands": [(2.0, 100), (1.33, 80), (1.0, 55), (0.8, 30), (-1e9, 10)]},
    {"key": "net_margin", "label": "Net Margin %", "weight": 0.15, "higher_better": True,
     "bands": [(15.0, 100), (8.0, 80), (3.0, 55), (0.0, 30), (-1e9, 10)]},
    {"key": "roce", "label": "ROCE %", "weight": 0.10, "higher_better": True,
     "bands": [(20.0, 100), (12.0, 80), (6.0, 55), (0.0, 30), (-1e9, 10)]},
]

# weighted-score → (grade, band)
_GRADE_BANDS = [
    (85, "CG-1", "Strong"),
    (75, "CG-2", "Strong"),
    (65, "CG-3", "Acceptable"),
    (55, "CG-4", "Acceptable"),
    (45, "CG-5", "Watch"),
    (35, "CG-6", "Watch"),
    (25, "CG-7", "Substandard"),
    (0,  "CG-8", "Substandard"),
]


def _band_points(value: float, bands: List, higher_better: bool) -> int:
    if higher_better:
        for threshold, points in bands:
            if value >= threshold:
                return points
    else:
        for threshold, points in bands:
            if value <= threshold:
                return points
    return bands[-1][1]


def compute_scorecard(financials: Dict, ratios: Dict) -> Dict[str, Any]:
    """Return {grade, band, score, rated, factors:[...], note}. Deterministic."""
    ratios = ratios or {}
    factors: List[Dict[str, Any]] = []
    weighted_sum = 0.0
    weight_total = 0.0

    for f in _FACTORS:
        value = as_number(ratios.get(f["key"]))
        if value is None:
            factors.append({"label": f["label"], "value": None, "points": None,
                            "weight_pct": round(f["weight"] * 100), "available": False})
            continue
        points = _band_points(value, f["bands"], f["higher_better"])
        factors.append({"label": f["label"], "value": round(value, 2), "points": points,
                        "weight_pct": round(f["weight"] * 100), "available": True})
        weighted_sum += points * f["weight"]
        weight_total += f["weight"]

    available = [f for f in factors if f["available"]]
    if len(available) < 2 or weight_total <= 0:
        return {
            "grade": "Unrated", "band": "Unrated", "score": None, "rated": False,
            "factors": factors,
            "note": "Insufficient ratio data to compute an internal rating (need at least 2 core ratios).",
        }

    score = round(weighted_sum / weight_total, 1)  # renormalise over available weights
    grade, band = next((g, b) for cut, g, b in _GRADE_BANDS if score >= cut)
    return {
        "grade": grade, "band": band, "score": score, "rated": True,
        "factors": factors,
        "note": "Rule-based internal rating computed from the financial spread. Indicative — subject to RM/credit-officer override.",
    }


_GRADES = [g for _c, g, _b in _GRADE_BANDS]
_BAND_OF = {g: b for _c, g, b in _GRADE_BANDS}


def apply_caps(sc: Dict[str, Any], cm: Dict[str, Any], flags: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Limit the grade where a weighted average hides a weakness.

    The scorecard averages six latest-year ratios, so Krsnaa scored CG-1 with 140
    debtor days and four years of negative free cash flow. A cap never improves a
    grade, and each one applied is listed under the scorecard."""
    if not sc.get("rated"):
        return sc
    act = cm.get("actuals") or []
    last = act[-1] if act else {}
    caps: List[tuple] = []
    high = [f["title"] for f in flags if f.get("severity") == "high"]
    if len(high) >= 2:
        caps.append(("CG-5", f"{len(high)} high-severity risk flags ({', '.join(high)})"))
    elif high:
        caps.append(("CG-3", f"high-severity risk flag ({high[0]})"))
    proj = [r["dscr"] for r in (cm.get("projections") or {}).get("rows") or [] if r.get("dscr") is not None]
    if proj and min(proj) < 1.0:
        caps.append(("CG-6", f"projected DSCR falls to {min(proj):.2f}x"))
    elif proj and min(proj) < 1.25:
        caps.append(("CG-4", f"projected DSCR falls to {min(proj):.2f}x"))
    fcf = [a.get("fcf") for a in recent(act)]
    if len(fcf) == 3 and all(v is not None and v < 0 for v in fcf):
        caps.append(("CG-2", "free cash flow negative in each of the last 3 years"))
    nw = last.get("net_worth")
    if nw is not None and nw <= 0:
        caps.append(("CG-8", "negative net worth" if nw < 0 else "nil net worth"))
    binding = [(g, why) for g, why in caps if _GRADES.index(g) > _GRADES.index(sc["grade"])]
    if not binding:
        return sc
    grade = max((g for g, _w in binding), key=_GRADES.index)
    return {**sc, "grade": grade, "band": _BAND_OF[grade], "uncapped_grade": sc["grade"],
            "caps": [f"No better than {g}: {why}" for g, why in binding]}


def format_scorecard_md(sc: Dict[str, Any]) -> str:
    """Render the scorecard as a markdown block for the CAM."""
    if not sc:
        return ""
    lines = ["## Internal Credit Rating (Model)", ""]
    if not sc.get("rated"):
        lines += [f"_{sc.get('note', 'Unrated.')}_", ""]
        return "\n".join(lines)
    lines += [
        f"**Grade: {sc['grade']} — {sc['band']}**  |  Model score: {sc['score']}/100",
        "",
        "| Factor | Value | Weight | Score |",
        "|---|---|---|---|",
    ]
    for f in sc["factors"]:
        val = "N/A" if f["value"] is None else f["value"]
        pts = "—" if f["points"] is None else f["points"]
        lines.append(f"| {f['label']} | {val} | {f['weight_pct']}% | {pts} |")
    if sc.get("caps"):
        lines += ["", f"The score alone gives {sc['uncapped_grade']}. Limits applied:", ""]
        lines += [f"- {c}" for c in sc["caps"]]
    lines += ["", f"_{sc['note']}_", ""]
    return "\n".join(lines)
