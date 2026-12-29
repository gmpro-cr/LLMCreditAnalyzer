"""Deep Screener.in fetch for a CMA-style spread. No LLM.

The company page gives only top-level lines (Borrowings, Other Assets, ...). The
schedules API behind each "+" button breaks them into the items a credit spread
needs: long/short-term borrowings, trade payables, inventories, receivables,
cash, gross block, cost structure, exceptional items and working-capital
movements. Quarterly results and the category-wise shareholding come from the
same page.

Schedules API quirk (verified 2026-10-11): passing `consolidated` with ANY value
returns consolidated figures; omitting it returns standalone.
"""
import logging
import re
from typing import Any, Dict, List, Optional

import screener_http

logger = logging.getLogger(__name__)

SCREENER_BASE = "https://www.screener.in"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
N_YEARS = 5
N_QUARTERS = 5

# (parent row, page section) -> expanded on the schedules API
_SCHEDULES = [
    ("Borrowings", "balance-sheet"),
    ("Other Liabilities", "balance-sheet"),
    ("Other Assets", "balance-sheet"),
    ("Fixed Assets", "balance-sheet"),
    ("Expenses", "profit-loss"),
    ("Other Income", "profit-loss"),
    ("Cash from Operating Activity", "cash-flow"),
    ("Cash from Investing Activity", "cash-flow"),
]

_YEAR_RE = re.compile(r"^[A-Z][a-z]{2} \d{4}$")
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
# Amounts earned over a period (scaled when the period is not 12 months), as opposed to balances.
_FLOWS = ("sales", "expenses", "ebitda", "other_income", "exceptional_items", "other_income_normal", "interest",
          "depreciation", "pbt", "pat", "eps", "cfo", "cfi", "cff", "net_cash_flow", "wc_receivables", "wc_inventory",
          "wc_payables", "direct_taxes", "capex_fixed_assets")


def _label(head: str) -> str:
    """'Mar 2026 18m' -> 'Mar 2026', the label the other tables use for the same period."""
    return re.sub(r"\s+\d+m$", "", head.strip())


def year_index(label: str) -> int:
    """Months since year 0, so 'Dec 2025' sorts before 'Mar 2026'."""
    return int(label[-4:]) * 12 + _MONTHS.index(label[:3])


def _period_months(soup) -> Dict[str, int]:
    """{period: months} for annual columns that do not cover 12 months. Companies that
    change year-end report one long or short period, labelled ('18m') or not."""
    sec = soup.find("section", id="profit-loss") if soup else None
    heads = [th.get_text(" ", strip=True) for th in sec.find("tr").find_all("th")] if sec and sec.find("tr") else []
    out, prev = {}, None
    for h in heads:
        lab = _label(h)
        if not _YEAR_RE.match(lab):
            continue
        said = re.search(r"(\d+)m$", h)
        gap = year_index(lab) - prev if prev is not None else 12
        months = int(said.group(1)) if said else gap if 3 <= gap <= 18 else 12
        if months != 12:
            out[lab] = months
        prev = year_index(lab)
    return out


def num(val) -> Optional[float]:
    """'1,812' -> 1812.0, '16.11%' -> 16.11, '-0' -> 0.0, '' / '-' -> None."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[,\s%₹]", "", str(val))
    if s in ("", "-", "--", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _table(soup, section_id: str) -> Dict[str, Dict[str, str]]:
    """{row label: {column header: cell text}} for a Screener section table."""
    sec = soup.find("section", id=section_id) if soup else None
    tbl = sec.find("table") if sec else None
    if not tbl:
        return {}
    rows = tbl.find_all("tr")
    if len(rows) < 2:
        return {}
    heads = [_label(th.get_text(" ", strip=True)) for th in rows[0].find_all("th")]
    out: Dict[str, Dict[str, str]] = {}
    for tr in rows[1:]:
        tds = tr.find_all("td")
        if not tds:
            continue
        label = tds[0].get_text(" ", strip=True).replace("+", "").strip()
        if label:
            out[label] = dict(zip(heads[1:], [td.get_text(" ", strip=True) for td in tds[1:]]))
    return out


def _series(row: Dict[str, Any], periods: List[str]) -> List[Optional[float]]:
    return [num((row or {}).get(p)) for p in periods]


def fetch_schedules(company_id: str, consolidated: bool) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """{parent: {item: {period: value}}}. Raises SourceBusy when Screener will not answer:
    a spread with holes gives wrong ratios, not fewer of them."""
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for parent, section in _SCHEDULES:
        params = {"parent": parent, "section": section}
        if consolidated:
            params["consolidated"] = "true"
        r = screener_http.get(f"{SCREENER_BASE}/api/company/{company_id}/schedules/",
                              params=params, headers=HEADERS, timeout=15)
        try:
            r.raise_for_status()
            data = r.json()
        except Exception as e:  # noqa: BLE001 — this company has no such schedule
            logger.warning(f"[ScreenerDeep] schedule {parent} failed: {e}")
            continue
        if isinstance(data, dict):
            out[parent] = {k: {_label(p): x for p, x in v.items()} for k, v in data.items() if isinstance(v, dict)}
    return out


def _sched(sched: Dict, parent: str, item: str, years: List[str]) -> List[Optional[float]]:
    """A schedule line as a year series; matches the item label case-insensitively."""
    rows = sched.get(parent) or {}
    for k, v in rows.items():
        if k.strip().lower() == item.lower():
            return _series(v, years)
    return [None] * len(years)


def _add(*series: List[Optional[float]]) -> List[Optional[float]]:
    out = []
    for vals in zip(*series):
        nums = [v for v in vals if v is not None]
        out.append(round(sum(nums), 2) if nums else None)
    return out


def build_spread(soup, sched: Dict, basis: str) -> Dict[str, Any]:
    """Annual spread (last N_YEARS), quarterly results and shareholding."""
    pl, bs, cf, rat = (_table(soup, s) for s in ("profit-loss", "balance-sheet", "cash-flow", "ratios"))
    sales_row = pl.get("Sales") or pl.get("Revenue") or {}
    years = sorted([k for k in sales_row if _YEAR_RE.match(k)], key=year_index)[-N_YEARS:]
    for i in range(len(years) - 1, 0, -1):  # ABB's consolidated page jumps from 2012 to 2024
        if year_index(years[i]) - year_index(years[i - 1]) > 18:
            years = years[i:]
            break
    if not years:
        return {}
    broad, industry = industry_of(soup)

    def p(label):
        return _series(pl.get(label, {}), years)

    def b(label):
        return _series(bs.get(label, {}), years)

    def c(label):
        return _series(cf.get(label, {}), years)

    rows: Dict[str, List[Optional[float]]] = {
        # P&L
        "sales": p("Sales") if pl.get("Sales") else p("Revenue"),
        "expenses": p("Expenses"),
        "ebitda": p("Operating Profit"),
        "opm_pct": p("OPM %"),
        "other_income": p("Other Income"),
        "exceptional_items": _sched(sched, "Other Income", "Exceptional items", years),
        "other_income_normal": _sched(sched, "Other Income", "Other income normal", years),
        "interest": p("Interest"),
        "depreciation": p("Depreciation"),
        "pbt": p("Profit before tax"),
        "tax_pct": p("Tax %"),
        "pat": p("Net Profit"),
        "eps": p("EPS in Rs"),
        "dividend_payout_pct": p("Dividend Payout %"),
        # cost structure (% of sales)
        "material_cost_pct": _sched(sched, "Expenses", "Material Cost %", years),
        "manufacturing_cost_pct": _sched(sched, "Expenses", "Manufacturing Cost %", years),
        "employee_cost_pct": _sched(sched, "Expenses", "Employee Cost %", years),
        "other_cost_pct": _sched(sched, "Expenses", "Other Cost %", years),
        # Balance sheet
        "equity_capital": b("Equity Capital"),
        "reserves": b("Reserves"),
        "borrowings": b("Borrowings") if bs.get("Borrowings") else b("Borrowing"),  # lenders: "Borrowing"
        "deposits": b("Deposits"),
        "lt_borrowings": _sched(sched, "Borrowings", "Long term Borrowings", years),
        "st_borrowings": _sched(sched, "Borrowings", "Short term Borrowings", years),
        "lease_liabilities": _sched(sched, "Borrowings", "Lease Liabilities", years),
        "other_liabilities": b("Other Liabilities"),
        "trade_payables": _sched(sched, "Other Liabilities", "Trade Payables", years),
        "advance_from_customers": _sched(sched, "Other Liabilities", "Advance from Customers", years),
        "other_liability_items": _sched(sched, "Other Liabilities", "Other liability items", years),
        "non_controlling_interest": _sched(sched, "Other Liabilities", "Non controlling int", years),
        "total_liabilities": b("Total Liabilities"),
        "net_block": b("Fixed Assets"),
        # "Gross Block" is a header row in the schedule; the block is its components.
        "gross_block": _add(*[_sched(sched, "Fixed Assets", item, years) for item in (
            "Land", "Building", "Plant Machinery", "Equipments", "Furniture n fittings",
            "Railway sidings", "Vehicles", "Intangible Assets", "Other fixed assets")]),
        "accumulated_depreciation": _sched(sched, "Fixed Assets", "Accumulated Depreciation", years),
        "cwip": b("CWIP"),
        "investments": b("Investments"),
        "other_assets": b("Other Assets"),
        "inventories": _sched(sched, "Other Assets", "Inventories", years),
        "receivables": _sched(sched, "Other Assets", "Trade receivables", years),
        "cash": _sched(sched, "Other Assets", "Cash Equivalents", years),
        "loans_advances": _sched(sched, "Other Assets", "Loans n Advances", years),
        "other_asset_items": _sched(sched, "Other Assets", "Other asset items", years),
        "total_assets": b("Total Assets"),
        # Cash flow
        "cfo": c("Cash from Operating Activity"),
        "cfi": c("Cash from Investing Activity"),
        "cff": c("Cash from Financing Activity"),
        "net_cash_flow": c("Net Cash Flow"),
        "wc_receivables": _sched(sched, "Cash from Operating Activity", "Receivables", years),
        "wc_inventory": _sched(sched, "Cash from Operating Activity", "Inventory", years),
        "wc_payables": _sched(sched, "Cash from Operating Activity", "Payables", years),
        "direct_taxes": _sched(sched, "Cash from Operating Activity", "Direct taxes", years),
        "capex_fixed_assets": _add(_sched(sched, "Cash from Investing Activity", "Fixed assets purchased", years),
                                   _sched(sched, "Cash from Investing Activity", "Fixed assets sold", years)),
        # Screener ratios
        "debtor_days": _series(rat.get("Debtor Days", {}), years),
        "inventory_days": _series(rat.get("Inventory Days", {}), years),
        "payable_days": _series(rat.get("Days Payable", {}), years),
        "cash_conversion_cycle": _series(rat.get("Cash Conversion Cycle", {}), years),
        "working_capital_days": _series(rat.get("Working Capital Days", {}), years),
        "roce_pct": _series(rat.get("ROCE %", {}), years),
    }
    rows["net_worth"] = _add(rows["equity_capital"], rows["reserves"])
    months = {y: m for y, m in _period_months(soup).items() if y in years}
    for y, m in months.items():
        i = years.index(y)
        for k in _FLOWS:
            if rows[k][i] is not None:
                rows[k][i] = round(rows[k][i] * 12 / m, 2)

    ttm = {}
    if "TTM" in sales_row:
        ttm = {"sales": num(sales_row.get("TTM")), "pat": num((pl.get("Net Profit") or {}).get("TTM")),
               "ebitda": num((pl.get("Operating Profit") or {}).get("TTM"))}

    return {
        "basis": basis,
        "years": years,
        "rows": rows,
        "ttm": ttm,
        "period_months": months,  # annualised above
        "industry": industry,
        "fi": ("insurer" if broad == "Insurance" else "bank" if broad == "Banks" or bs.get("Deposits") and pl.get("Financing Profit")
               else "nbfc" if broad == "Finance" or pl.get("Financing Profit") else None),
        "quarters": _quarters(soup),
        "shareholding": _shareholding(soup),
    }


def industry_of(soup) -> tuple:
    """(broad industry, industry) from Screener's classification links."""
    get = lambda t: next((a.get_text(" ", strip=True) for a in soup.find_all("a", title=t)), "")  # noqa: E731
    return get("Broad Industry"), get("Industry")


def _quarters(soup) -> Dict[str, Any]:
    q = _table(soup, "quarters")
    sales = q.get("Sales") or q.get("Revenue") or {}
    periods = [k for k in sales if re.match(r"^[A-Z][a-z]{2} \d{4}$", k)]
    if not periods:
        return {}
    # Keep the last N plus the same quarter a year earlier for YoY comparisons.
    keep = periods[-(N_QUARTERS + 4):]
    return {
        "periods": keep,
        "rows": {
            "sales": _series(sales, keep),
            "expenses": _series(q.get("Expenses", {}), keep),
            "ebitda": _series(q.get("Operating Profit", {}), keep),
            "opm_pct": _series(q.get("OPM %", {}), keep),
            "other_income": _series(q.get("Other Income", {}), keep),
            "interest": _series(q.get("Interest", {}), keep),
            "depreciation": _series(q.get("Depreciation", {}), keep),
            "pbt": _series(q.get("Profit before tax", {}), keep),
            "pat": _series(q.get("Net Profit", {}), keep),
            "gnpa": _series(q.get("Gross NPA %", {}), keep),
            "nnpa": _series(q.get("Net NPA %", {}), keep),
        },
    }


def _shareholding(soup) -> Dict[str, Any]:
    """Quarterly shareholding by category (Promoters, FIIs, DIIs, Government, Public)."""
    sec = soup.find("section", id="shareholding") if soup else None
    node = sec.find(id="quarterly-shp") if sec else None
    tbl = (node or sec).find("table") if (node or sec) else None
    if not tbl:
        return {}
    rows = tbl.find_all("tr")
    heads = [th.get_text(" ", strip=True) for th in rows[0].find_all("th")][1:]
    keep = heads[-N_QUARTERS:]
    data: Dict[str, List[Optional[float]]] = {}
    for tr in rows[1:]:
        tds = tr.find_all("td")
        if not tds:
            continue
        label = tds[0].get_text(" ", strip=True).replace("+", "").strip()
        vals = dict(zip(heads, [td.get_text(" ", strip=True) for td in tds[1:]]))
        data[label] = _series(vals, keep)
    return {"periods": keep, "rows": data}


def segment_names(company_id: str) -> Dict[str, List[str]]:
    """Reported segment names (business, geography). Values need Screener premium,
    so only the names are used — the RM supplies the split."""
    from bs4 import BeautifulSoup
    out: Dict[str, List[str]] = {}
    for segtype, key in (("1", "business"), ("2", "geography")):
        try:
            r = screener_http.get(f"{SCREENER_BASE}/api/segments/{company_id}/profit-loss/{segtype}/",
                                  headers=HEADERS, timeout=15)
            r.raise_for_status()
        except Exception:
            continue
        names: List[str] = []
        for tr in BeautifulSoup(r.text, "html.parser").find_all("tr")[1:]:
            cell = tr.find(["td", "th"])
            label = cell.get_text(" ", strip=True) if cell else ""
            low = label.lower()
            if low.startswith("sales growth"):
                break  # the second block repeats the same names
            if not label or low.startswith(("sales", "less", "profit", "please")):
                continue
            if label not in names:
                names.append(label)
        if names:
            out[key] = names
    return out


def standalone_summary(soup) -> Dict[str, Any]:
    """Five-year headline figures of the borrower entity (standalone page)."""
    pl, bs = _table(soup, "profit-loss"), _table(soup, "balance-sheet")
    sales_row = pl.get("Sales") or pl.get("Revenue") or {}
    years = sorted([k for k in sales_row if _YEAR_RE.match(k)], key=year_index)[-N_YEARS:]
    if not years:
        return {}
    return {
        "years": years,
        "rows": {
            "sales": _series(sales_row, years),
            "ebitda": _series(pl.get("Operating Profit", {}), years),
            "interest": _series(pl.get("Interest", {}), years),
            "pat": _series(pl.get("Net Profit", {}), years),
            "borrowings": _series(bs.get("Borrowings") or bs.get("Borrowing") or {}, years),
            "net_worth": _add(_series(bs.get("Equity Capital", {}), years), _series(bs.get("Reserves", {}), years)),
            "investments": _series(bs.get("Investments", {}), years),
        },
    }


def page_basis(html: str) -> str:
    """Screener labels the figures 'Consolidated Figures' / 'Standalone Figures'."""
    m = re.search(r"(Consolidated|Standalone)\s+Figures", html or "")
    return m.group(1) if m else "Standalone"


def _usable_consolidated(cons, alone) -> bool:
    """False when the company publishes no consolidated accounts (an empty page), stopped
    publishing them, or has under three years of them while the standalone run is longer."""
    c, s = (build_spread(x, {}, "").get("years") or [] for x in (cons, alone))
    if not c or not s:
        return bool(c)
    return year_index(c[-1]) >= year_index(s[-1]) and (len(c) >= 3 or len(s) <= len(c))


def fetch_deep(slug: str, standalone_html: Optional[str] = None) -> Dict[str, Any]:
    """Consolidated spread (standalone when the company has no consolidated
    accounts) plus the standalone summary of the borrower entity."""
    from bs4 import BeautifulSoup
    out: Dict[str, Any] = {}
    pages = {}
    for kind, path in (("consolidated", f"/company/{slug}/consolidated/"), ("standalone", f"/company/{slug}/")):
        if kind == "standalone" and standalone_html:  # already fetched by the caller
            pages[kind] = (standalone_html, BeautifulSoup(standalone_html, "lxml"))
            continue
        r = screener_http.get(SCREENER_BASE + path, headers=HEADERS, timeout=20)  # SourceBusy: never fall back to the other basis
        if r.status_code == 200:
            pages[kind] = (r.text, BeautifulSoup(r.text, "lxml"))
    if not pages:
        return {}
    if "consolidated" in pages and "standalone" in pages and not _usable_consolidated(pages["consolidated"][1], pages["standalone"][1]):
        del pages["consolidated"]
    html, soup = pages.get("consolidated") or pages["standalone"]
    basis = page_basis(html) if "consolidated" in pages else "Standalone"
    m = re.search(r'data-company-id="(\d+)"', html)
    company_id = m.group(1) if m else ""
    sched = fetch_schedules(company_id, consolidated=(basis == "Consolidated")) if company_id else {}
    out = build_spread(soup, sched, basis)
    if not out:
        return {}
    out["company_id"] = company_id
    out["url"] = f"{SCREENER_BASE}/company/{slug}/" + ("consolidated/" if basis == "Consolidated" else "")
    if company_id:
        out["segments"] = segment_names(company_id)
    if basis == "Consolidated" and "standalone" in pages:
        out["standalone"] = standalone_summary(pages["standalone"][1])
    return out
