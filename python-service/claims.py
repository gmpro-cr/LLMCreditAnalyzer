"""Check what the commentary SAYS about its figures, where grounding.py checks that they exist.

Three families, each from errors read in saved memos whose figures were all real:
- basis:     a standalone figure presented as consolidated, or the reverse
- growth:    a rate or amount tied to the wrong year or period
- direction: "turned positive", "recovery to", "steady reduction", "ahead of" against the series

Built for precision: a claim is reported only when the accounts contradict it. Silence is not proof
that a sentence is right, so the UI must not say so. No LLM, no I/O.
"""
import re
from typing import Any, Dict, List, Optional, Tuple

from cma import missing_years

_AMT = r"-?₹\s?-?([\d,]+(?:\.\d+)?)\s*(?:Cr\b|crores?\b)"
_FY = r"FY\s?(?:20)?(\d{2})(?!\d|\s?E)"
_PCT = r"(-?\d+(?:\.\d+)?)\s?%"
METRICS = [
    ("fcf", "Free cash flow", r"free cash flows?|\bFCF\b"),
    ("cfo", "Operating cash flow", r"operating cash flows?|\bOCF\b|cash flows? from operations"),
    ("cash_accruals", "Cash accruals", r"cash accruals?"),
    ("interest", "Interest", r"interest (?:costs?|expenses?|obligations?)|finance costs?"),
    ("depreciation", "Depreciation", r"depreciation"),
    ("net_worth", "Net worth", r"net worth|\bTNW\b"),
    ("total_debt", "Total debt", r"total (?:debt|borrowings)(?!\s*(?:/|-?to-?|service))|(?<!term )(?<!net )\bdebt(?= (?:reduction|levels?))"),
    ("ebitda", "EBITDA", r"\bEBITDA\b(?! margin)"),
    ("pat", "PAT", r"\bPAT\b(?! margin)|profit after tax|net profit\b"),
    ("sales", "Sales", r"net sales|\bsales\b|\brevenues?\b|turnover|top[- ]line"),
    ("", "", r"(?:EBITDA|PAT|profit) margins?|\bmargins?\b|capex|capital expenditure|other income|exceptional items?|term debt|"
             r"(?:short-term|working capital|WC)[\w /-]*borrowings|\b(?:debtor|inventory|creditor) days|\bPBT\b|current (?:assets|liabilities)"),
]
_METRIC = re.compile("|".join(f"(?P<m{i}>{rx})" for i, (_k, _l, rx) in enumerate(METRICS)), re.I)
LABEL = {k: lab for k, lab, _r in METRICS}
_UP = r"grew|grow(?:n|ing|th)?|rose|ris(?:e|en|ing)|increas(?:e|ed|ing)|expand(?:ed|ing)|expansion|climb(?:ed|ing)|surg(?:ed|ing)"
_DOWN = r"fell|fall(?:en|ing)?|declin(?:e|ed|ing)|decreas(?:e|ed|ing)|contract(?:ed|ing|ion)|dropp(?:ed|ing)|reduc(?:ed|ing|tion)|deleverag(?:ed|ing)"
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(20\d{2})"
# Other companies' figures: only the comparison and peer-basis rules apply.
_OTHERS = ("peer_comparison", "industry_analysis", "group_organogram")


def _n(s: str) -> float:
    return float(s.replace(",", ""))


def _amt(v: float) -> str:
    return f"₹{v:,.0f} Cr" if abs(v) >= 100 else f"₹{v:,.1f} Cr"


def _low(metric: str) -> str:
    return LABEL[metric] if LABEL[metric].isupper() else LABEL[metric].lower()


def _year(label: Any) -> Optional[int]:
    m = re.search(r"(?:19|20)(\d{2})", str(label))
    return int(m.group(1)) if m else None


def _same(a: float, b: Optional[float]) -> bool:
    return b is not None and abs(abs(a) - abs(b)) <= (0.6 if abs(a) >= 10 else 0.06)


class Facts:
    """The year series the sentences are tested against, by basis."""

    def __init__(self, ctx: Dict[str, Any]):
        cm, deep = ctx["cma"], ctx["deep"] or {}
        self.act = cm.get("actuals") or []
        self.main = str(cm.get("basis") or "Consolidated").lower()
        self.years = [y for y in (_year(a["year"]) for a in self.act) if y is not None]
        self.series: Dict[str, Dict[str, Dict[int, float]]] = {self.main: {
            k: {_year(a["year"]): a[k] for a in self.act if a.get(k) is not None and _year(a["year"]) is not None} for k in LABEL if k}}
        sa = deep.get("standalone") or {}
        if sa.get("years") and self.main == "consolidated":
            names = {"sales": "sales", "ebitda": "ebitda", "pat": "pat", "interest": "interest", "net_worth": "net_worth", "total_debt": "borrowings"}
            self.series["standalone"] = {k: {_year(y): v for y, v in zip(sa["years"], (sa.get("rows") or {}).get(src) or []) if v is not None}
                                         for k, src in names.items()}
        q = deep.get("quarters") or {}
        self.opm = {str(p)[:3].lower() + str(p)[-4:]: v for p, v in zip(q.get("periods") or [], (q.get("rows") or {}).get("opm_pct") or []) if v is not None}
        self.last_q = str((q.get("periods") or [""])[-1])
        self.points = " ".join(str(p) for p in ctx.get("key_points") or [])
        self.gone = {int(y[2:]) for y in missing_years(self.act)}

    def get(self, basis: str, metric: str, year: Optional[int]) -> Optional[float]:
        return self.series.get(basis, {}).get(metric, {}).get(year)

    def growth(self, basis: str, metric: str, year: int) -> Optional[float]:
        now, was = self.get(basis, metric, year), self.get(basis, metric, year - 1)
        return None if now is None or not was or was < 0 else (now / was - 1) * 100

    def cagrs(self, metric: str) -> List[Tuple[str, int, float]]:
        """(basis, years, rate) to the latest year, from every reported start."""
        out = []
        for basis, by in self.series.items():
            s = by.get(metric) or {}
            if not s or self.years[-1] not in s or s[self.years[-1]] <= 0:
                continue
            out += [(basis, self.years[-1] - y, ((s[self.years[-1]] / v) ** (1 / (self.years[-1] - y)) - 1) * 100)
                    for y, v in s.items() if y < self.years[-1] and v > 0]
        return out


def _sentences(text: str):
    for line in re.split(r"\n|\|", re.sub(r"[*`]", "", text or "").replace("\u2011", "-").replace("\u202f", " ").replace("\u00a0", " ")):
        for s in re.split(r"(?<=[.;!?])\s+(?=[A-Z\[(-])", line):
            if len(s.strip()) > 8:
                yield " ".join(s.split()).lstrip("- •")


def _metric_at(s: str, pos: int) -> str:
    """The measure being discussed at pos: the last one named before it. "" = a measure not tracked."""
    found = ""
    for m in _METRIC.finditer(s, 0, pos):
        found = METRICS[int(m.lastgroup[1:])][0]
    return found


def _basis_at(s: str, pos: int) -> Optional[str]:
    hits = re.findall(r"standalone|consolidated", s[:pos], re.I)
    return hits[-1].lower() if hits else None


def _basis_and_year(s: str, f: Facts):
    for m in re.finditer(_AMT, s):
        metric = _metric_at(s, m.start())
        if not metric or re.search(r"project|estimat", s[max(0, m.start() - 40):m.start()], re.I):
            continue
        v, said = _n(m.group(1)), _basis_at(s, m.start())
        ym = re.match(r"[\s,(]*(?:(?:in|for|as of|as at|at|during|by|of)\s+)?" + _FY, s[m.end():], re.I)
        year = int(ym.group(1)) if ym else f.years[-1]
        want = said or f.main
        other = "standalone" if want == "consolidated" else "consolidated"
        here, there = f.get(want, metric, year), f.get(other, metric, year)
        if here is None or _same(v, here):
            continue
        # Unlabelled and undated amounts are often quarters or segments: only test what is stated.
        if (said or ym) and v >= 10 and _same(v, there) and abs(there - here) > 0.01 * abs(here):
            yield "basis", f"{_amt(v)} is the {other} {_low(metric)} for FY{year:02d}; the {want} figure is {_amt(here)}"
        elif ym and v >= 100:
            at = [y for y, x in f.series.get(want, {}).get(metric, {}).items() if _same(v, x)]
            if at:
                yield "growth", f"{_amt(v)} is {_low(metric)} for FY{at[0]:02d}; FY{year:02d} is {_amt(here)}"


def _rates(s: str, f: Facts):
    # "up 11.2% YoY from ₹15,682 Cr" after the later amount, or "9.7% from ₹A to ₹B".
    pair = [(m.group(1), m.group(2), m.group(3), m.group(0)) for m in re.finditer(rf"{_AMT}[^₹%;]{{0,60}}?{_PCT}[^₹%;]{{0,40}}?\bfrom {_AMT}(?![^₹%;]{{0,25}}\bto ₹)", s)]
    pair += [(m.group(3), m.group(1), m.group(2), m.group(0)) for m in re.finditer(rf"{_PCT}[^₹%;]{{0,40}}?\bfrom {_AMT}[^₹%;]{{0,25}}\bto {_AMT}", s)]
    for now, pct, was, span in pair:
        now, pct, was = _n(now), float(pct), _n(was)
        if was <= 0 or re.search(r"CAGR|margin", span, re.I):
            continue
        real = (now / was - 1) * 100
        if abs(abs(real) - abs(pct)) > max(0.6, 100 / was):
            yield "growth", f"{_amt(was)} to {_amt(now)} is a change of {real:.1f}%, not {abs(pct):.1f}%"
    seen = set()
    for rx, order in ((rf"(\d)[\s-]*(?:yr|years?)[\s-]+(?:[\w-]+ ){{0,2}}CAGR[^.\d%]{{0,25}}{_PCT}", (1, 2)),
                      (rf"{_PCT}\s+(?:over (?:a )?)?(\d)[\s-]*(?:yr|years?)[\s-]+(?:[\w-]+ ){{0,2}}CAGR", (2, 1))):
        for m in re.finditer(rx, s, re.I):
            n, pct = int(m.group(order[0])), float(m.group(order[1]))
            metric = "pat" if re.search(r"\bPAT\b|profit", m.group(0), re.I) else "sales"
            rates = f.cagrs(metric)
            if (n, pct) in seen or not rates or re.search(r"industry|market|segment|peer", s[max(0, m.start() - 40):m.start()], re.I) or any(k == n and abs(r - pct) < 0.15 for _b, k, r in rates):
                continue
            seen.add((n, pct))
            elsewhere = [k for _b, k, r in rates if abs(r - pct) < 0.06]
            real = next((r for b, k, r in rates if b == f.main and k == n), None)
            if elsewhere:
                yield "growth", f"{pct:.1f}% is the {elsewhere[0]}-yr rate" + (f"; the {n}-yr rate is {real:.1f}%" if real is not None else f", not {n}-yr")
            elif real is not None:
                yield "growth", f"The {n}-yr {_low(metric)} CAGR is {real:.1f}%, not {pct:.1f}%"
    if "standalone" not in f.series and not f.gone:
        return
    for m in re.finditer(_PCT, s):
        near = s[max(0, m.start() - 30):m.end() + 25]
        metric, pct = _metric_at(s, m.start()), abs(float(m.group(1)))
        if metric not in ("sales", "ebitda", "pat") or not re.search(r"\bYoY\b|year-on-year", near, re.I) or re.search(r"CAGR", near):
            continue
        ym = re.match(r"[^.%₹]{0,20}?" + _FY, s[m.end():])
        year, said = int(ym.group(1)) if ym else f.years[-1], _basis_at(s, m.start())
        if said:
            other = "standalone" if said == "consolidated" else "consolidated"
            here, there = f.growth(said, metric, year), f.growth(other, metric, year)
            if here is not None and there is not None and abs(abs(there) - pct) < 0.06 and abs(abs(here) - pct) > 0.15:
                yield "basis", f"{pct:.1f}% is {other} {_low(metric)} growth for FY{year:02d}; {said} growth is {here:.1f}%"


def _across_gap(s: str, f: Facts):
    """A change over a missing year quoted as one year's growth."""
    sales = f.series[f.main]["sales"]
    for y in f.years:
        was = max((k for k in sales if k < y), default=None)
        if was is None or not (y - 1) in f.gone or y not in sales or sales[was] <= 0:
            continue
        pct = (sales[y] / sales[was] - 1) * 100
        if re.search(rf"(?<![\d.]){re.escape(f'{pct:.1f}')}\s?%", s) and not re.search(r"two[- ]year|over two|2-y", s, re.I):
            yield "growth", f"{pct:.1f}% is the change from FY{was:02d} to FY{y:02d}: FY{y - 1:02d} is missing from the accounts"


def _direction(s: str, f: Facts):
    for m in re.finditer(r"turn(?:ed|ing)? positive", s, re.I):
        metric = _metric_at(s, m.start())
        ym = re.search(r"^(?:(?!\bvs|versus|compared|against|following|from)[^.;]){0,45}?" + _FY, s[m.end():])
        year = int(ym.group(1)) if ym else f.years[-1]
        # The latest reported year before it: the year just before may be missing from the accounts.
        was = max((y for y in f.series[f.main].get(metric, {}) if y < year), default=None)
        before = f.get(f.main, metric, was)
        if metric and before is not None and before > 0 and not re.search(r"net loss|from a loss|from negative", s, re.I):
            yield "direction", f"{LABEL[metric]} was already positive in FY{was:02d} ({_amt(before)})"
    for m in re.finditer(rf"(?:recover\w*|rebound\w*)\s+to {_AMT}[\s,(]*(?:in\s+)?{_FY}", s, re.I):
        metric, v, year = _metric_at(s, m.start()), _n(m.group(1)), int(m.group(2))
        before = f.get(_basis_at(s, m.start()) or f.main, metric, year - 1)
        if metric and before is not None and v < before:
            yield "direction", f"{LABEL[metric]} fell in FY{year:02d}, from {_amt(before)} to {_amt(v)}"
    for m in re.finditer(rf"\b(?:(?P<up>{_UP})|(?P<down>{_DOWN}))\b[^₹.;%]{{0,30}}?\bfrom (-?)₹\s?(-?)([\d,.]+) Cr[^₹.;%]{{0,30}}?\bto (-?)₹\s?(-?)([\d,.]+) Cr", s, re.I):
        a = _n(m.group(5).rstrip(".,")) * (-1 if m.group(3) or m.group(4) else 1)
        b = _n(m.group(8).rstrip(".,")) * (-1 if m.group(6) or m.group(7) else 1)
        if (m.group("up") and b < a) or (m.group("down") and b > a):
            yield "direction", f"{_amt(a)} to {_amt(b)} is {'a fall' if b < a else 'a rise'}"
    for m in re.finditer(rf"\b(?:consistent(?:ly)?|stead(?:y|ily)|continuous(?:ly)?)\b(?P<mid>(?: [\w-]+){{0,3}}?) (?:(?P<up>{_UP})|(?P<down>{_DOWN}))\b", s, re.I):
        if re.search(r"project|forecast|expected|FY\s?\d{2}E", s[max(0, m.start() - 60):m.end()], re.I) or re.match(r"[^.;]{0,30}FY\s?\d{2}E", s[m.end():]):
            continue
        metric = _metric_at(s, m.end()) or next((METRICS[int(x.lastgroup[1:])][0] for x in _METRIC.finditer(s, m.start(), min(len(s), m.end() + 12))), "")
        vals = [(y, v) for y, v in sorted(f.series[f.main].get(metric, {}).items())]
        span = [int(y) for y in re.findall(_FY, s)]
        if len(span) >= 2:
            vals = [(y, v) for y, v in vals if min(span) <= y <= max(span)]
        up = bool(m.group("up"))
        bad = [(y0, v0, y1, v1) for (y0, v0), (y1, v1) in zip(vals, vals[1:]) if (v1 < v0 * 0.99 if up else v1 > v0 * 1.01) and v0 > 0]
        if metric and bad:
            y0, v0, y1, v1 = bad[-1]
            yield "direction", f"{LABEL[metric]} {'fell' if up else 'rose'} from {_amt(v0)} in FY{y0:02d} to {_amt(v1)} in FY{y1:02d}"
    now = f.opm.get(f.last_q[:3].lower() + f.last_q[-4:])
    for m in re.finditer(rf"\b(?:flat|stable|steady|unchanged|in line|identical)\b[^.;%₹]{{0,35}}?\b{_MON}", s, re.I):
        then = f.opm.get(m.group(1).lower() + m.group(2))
        if re.search(r"margin", s[:m.start()], re.I) and now is not None and then is not None and abs(now - then) >= 2:
            yield "direction", f"EBITDA margin was {then:.0f}% in {m.group(1).title()} {m.group(2)} and {now:.0f}% in {f.last_q}"


def _comparisons(s: str):
    """"ROCE of 12.7% ... ahead of Nephrocare (15.3%)"."""
    own = re.search(r"(?:\bof|\bat|\bis)\s+(?:a\s+)?" + _PCT, s)
    marks = list(re.finditer(r"(?P<up>ahead of|outperform\w*|exceed\w*|surpass(?:es|ing)|higher than)|(?P<down>trail\w*|behind|below|lower than)", s, re.I))
    for i, m in enumerate(marks):
        if not own or m.start() < own.end() or re.search(r"\bby\b|surpassed", s[m.start():m.end() + 4], re.I):
            continue
        mine, part = float(own.group(1)), s[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(s)]
        part = re.split(r"PAT margin|sales|growth|ROCE|revenue", part)[0]
        for name, pct in re.findall(r"([A-Z][\w&.' -]{2,40}?)\s*\((?:at )?(-?\d+(?:\.\d+)?)\s?%\)", part):
            if (m.group("up") and mine < float(pct)) or (m.group("down") and mine > float(pct)):
                yield "direction", f"{mine:.1f}% is {'lower' if mine < float(pct) else 'higher'} than {name.strip()} at {pct}%"


def peer_basis(ctx: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """(borrower's sales in the peer table, its latest quarter in this memo) when the peer row is on another basis."""
    own = (ctx["fin"].get("peer_self_metrics") or {}).get("sales_qtr_cr")
    sales = [v for v in (((ctx["deep"] or {}).get("quarters") or {}).get("rows") or {}).get("sales") or [] if v]
    if str(ctx["cma"].get("basis")).lower() != "consolidated" or not own or not sales or any(abs(own - v) <= 0.01 * v for v in sales[-3:]):
        return None
    return own, sales[-1]


def check(prose: Dict[str, str], ctx: Dict[str, Any]) -> List[Dict[str, str]]:
    """[{section, kind, excerpt, issue}]: statements the accounts contradict."""
    f = Facts(ctx)
    out: List[Dict[str, str]] = []
    if not f.years:
        return out
    for key, text in prose.items():
        said = set()
        for s in _sentences(text):
            rules = [_comparisons(s)] if key in _OTHERS else [_basis_and_year(s, f), _rates(s, f), _across_gap(s, f), _direction(s, f)]
            for kind, issue in (x for r in rules for x in r):
                if issue not in said:
                    said.add(issue)
                    out.append({"section": key, "kind": kind, "excerpt": s if len(s) <= 260 else s[:257].rstrip() + "…", "issue": issue})
        pb = peer_basis(ctx) if key == "peer_comparison" and text else None
        if pb and not re.search("standalone", text, re.I):
            first = next(_sentences(text), "")
            out.append({"section": key, "kind": "basis", "excerpt": first[:260],
                        "issue": f"The borrower's row in the peer table ({_amt(pb[0])} sales) is not consolidated (latest quarter {_amt(pb[1])}); say so"})
    return out
