"""Trace every figure in the drafted commentary back to the data it was given.

A figure is 'traced' when the same number (at the precision it is quoted) appears
in the evidence: spread, ratio tables, annual-report extracts, RM inputs, research.
That proves the number was not invented; it does not prove the sentence around it
is right, so the UI says "found in the source data", never "correct".
"""
import re
from typing import Any, Dict, List

_NUM = r"\d[\d,]*(?:\.\d+)?"
_FIG = re.compile(rf"(?P<cr>(?:₹|Rs\.?)\s?-?{_NUM}\s*(?:Cr\b|crores?\b))|(?P<x>(?<![\w.]){_NUM}x\b)|(?P<pct>(?<![\w.,]){_NUM}\s?%)", re.I)
_ANY = re.compile(rf"(?<![A-Za-z\d.]){_NUM}(?P<x>x\b)?")


def _value(s: str):
    digits = re.search(_NUM, s).group(0).replace(",", "")
    return float(digits), len(digits.split(".")[1]) if "." in digits else 0


def _pool(evidence: str):
    ratios, others = set(), set()
    # "Rs.5,021": the full stop would make it look like the tail of another number.
    for m in _ANY.finditer(re.sub(r"\bRs\.?\s?", "₹", evidence or "")):
        v, _ = _value(m.group(0))
        (ratios if m.group("x") else others).add(v)
    return sorted(ratios), sorted(others)


def _found(v: float, dp: int, pool: List[float]) -> bool:
    from bisect import bisect_left
    tol = 0.5 * 10 ** -dp + 1e-9
    i = bisect_left(pool, v - tol)
    return i < len(pool) and pool[i] <= v + tol


def check(prose: Dict[str, str], evidence: str) -> Dict[str, Any]:
    """{checked, traced, untraced: [{section, figure, excerpt}]}; one entry per figure per section."""
    ratios, others = _pool(evidence)
    checked = 0
    untraced: List[Dict[str, str]] = []
    for key, text in prose.items():
        seen = set()
        for m in _FIG.finditer(text or ""):
            checked += 1
            v, dp = _value(m.group(0))
            if _found(v, dp, ratios if m.lastgroup == "x" else others):
                continue
            fig = " ".join(m.group(0).split())
            if fig in seen:
                continue
            seen.add(fig)
            lo = max((text.rfind(s, 0, m.start()) for s in (". ", "\n", "|")), default=-1)
            ends = [i for i in (text.find(s, m.end()) for s in (". ", "\n", "|")) if i != -1]
            excerpt = " ".join(text[lo + 1:min(ends) if ends else len(text)].replace("*", "").split())
            if len(excerpt) > 220:
                at = max(0, m.start() - lo - 110)
                excerpt = "…" + excerpt[at:at + 220].strip() + "…"
            untraced.append({"section": key, "figure": fig, "excerpt": excerpt.lstrip("- .")})
    return {"checked": checked, "traced": checked - len(untraced), "untraced": untraced}
