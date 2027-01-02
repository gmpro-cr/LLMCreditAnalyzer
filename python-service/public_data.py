"""
Public data fetcher for listed Indian companies.
Scrapes Screener.in for 3-year financials (P&L, BS, CF, Ratios, Shareholding),
fetches live stock quote via yfinance, extracts company background and credit ratings.
"""
import os
import re
import json
import logging
import tempfile
import time
import httpx
from typing import Optional, Dict, Any, List

from cma import years_between
from finance_utils import derive_pat
from identity import name_match
from screener_http import SourceBusy, get as screener_get

logger = logging.getLogger(__name__)

SCREENER_BASE = "https://www.screener.in"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
}
N_YEARS = 3   # Number of annual years to extract for comparison tables


# ── Stock quote via yfinance ──────────────────────────────────────────────────

def fetch_stock_quote(symbol: str) -> dict:
    """Fetch live stock data for an NSE/BSE symbol."""
    try:
        import yfinance as yf
        for suffix in [".NS", ".BO"]:
            ticker = yf.Ticker(symbol.upper() + suffix)
            info = ticker.info
            price = info.get("currentPrice") or info.get("regularMarketPrice")
            if price:
                return {
                    "symbol": symbol.upper() + suffix,
                    "price": price,
                    "change_pct": round(
                        ((price - info.get("previousClose", price)) / info.get("previousClose", price) * 100), 2
                    ) if info.get("previousClose") else 0,
                    "market_cap_cr": round((info.get("marketCap", 0) or 0) / 1e7, 2),
                    "week_52_high": info.get("fiftyTwoWeekHigh"),
                    "week_52_low": info.get("fiftyTwoWeekLow"),
                    "pe_ratio": info.get("trailingPE"),
                    "book_value": info.get("bookValue"),
                    "exchange": "NSE" if suffix == ".NS" else "BSE",
                }
        return {}
    except Exception as e:
        logger.warning(f"Stock quote failed for {symbol}: {e}")
        return {}


# ── Screener.in scraping ──────────────────────────────────────────────────────

_PAGE_TTL = 600
_pages: Dict[str, tuple] = {}


def _screener_page(slug: str) -> Optional[str]:
    """Company page HTML, or None when there is no such company. Briefly cached: one
    fetch used to request the same page three times, which brings the 429 on sooner."""
    hit = _pages.get(slug)
    if hit and time.time() - hit[0] < _PAGE_TTL:
        return hit[1]
    resp = screener_get(f"{SCREENER_BASE}/company/{slug}/", headers=HEADERS, timeout=15)
    if resp.status_code != 200 or "/company/" not in str(resp.url):
        return None
    if len(_pages) >= 16:
        _pages.pop(min(_pages, key=lambda k: _pages[k][0]), None)
    _pages[slug] = (time.time(), resp.text)
    return resp.text


def _screener_has_page(slug: str) -> bool:
    return bool(_screener_page(slug))


def _screener_candidates(query: str) -> List[Dict[str, str]]:
    """Screener's own company search: [{name, slug}]."""
    try:
        resp = httpx.get(f"{SCREENER_BASE}/api/company/search/", params={"q": query, "v": 3}, headers=HEADERS, timeout=8)
        if resp.status_code == 429:
            raise SourceBusy("Screener is limiting requests")
        resp.raise_for_status()
        rows = resp.json()
    except SourceBusy:
        raise
    except Exception as e:
        logger.warning(f"[Screener] company search failed for {query!r}: {e}")
        return []
    return [{"name": r["name"], "slug": _company_slug(r["url"])} for r in rows
            if r.get("name") and _company_slug(r.get("url") or "")]


def _resolve_slug(symbol: str, company_name: str = "") -> Optional[str]:
    """Screener slug for an explicit ticker, else for a company whose listed name
    matches. Never a best guess: this used to fall back to a web search, which gave
    the unlisted Kala Private Limited the accounts of Tatva Chintan."""
    ticker = re.sub(r"\.(NS|BO)$", "", (symbol or "").strip().upper())
    if ticker and re.fullmatch(r"[A-Z0-9&-]{1,20}", ticker) and _screener_has_page(ticker):
        return ticker
    for name in filter(None, (company_name, symbol if " " in (symbol or "").strip() else "")):
        # Screener matches on the listed name, so retry without the legal suffix.
        short = re.sub(r"[\s,.]*\b(private|pvt|limited|ltd)\b\.?", "", name, flags=re.I).strip()
        for q in dict.fromkeys((name, short)):
            hit = next((c for c in _screener_candidates(q) if name_match(name, c["name"]) == "match"), None) if q else None
            if hit:
                return hit["slug"]
    return None


def _page_company(soup) -> str:
    h1 = soup.find("h1")
    return h1.get_text(" ", strip=True) if h1 else ""


def ensure_listed_name(financials: Dict[str, Any]) -> None:
    """Fill company_info.listed_name for cases saved before it was recorded, so they
    are checked against the borrower too. Best effort: left empty if Screener is down,
    which the credit stance then treats as unconfirmed."""
    ci = financials.get("company_info") or {}
    m = re.search(r"/company/([^/]+)/", (financials.get("deep") or {}).get("url") or financials.get("screener_url") or "")
    if ci.get("listed_name") or not m:
        return
    try:
        html = _screener_page(m.group(1))
    except SourceBusy:
        return
    if html:
        from bs4 import BeautifulSoup
        financials["company_info"] = {**ci, "listed_name": _page_company(BeautifulSoup(html, "lxml"))}


def _parse_number(val: str) -> Optional[float]:
    """Parse '1,234.56' → 1234.56, '-' → None."""
    if not val or val.strip() in ('-', '', 'N/A', '--'):
        return None
    cleaned = re.sub(r'[,\s%]', '', val.strip())
    try:
        return float(cleaned)
    except ValueError:
        return None


def _extract_table_section(soup, section_id: str) -> Dict[str, Dict[str, str]]:
    """Extract a financial table section from Screener HTML into {row_name: {col: value}}."""
    try:
        section = soup.find("section", id=section_id)
        if not section:
            return {}
        table = section.find("table")
        if not table:
            return {}
        rows = table.find_all("tr")
        if len(rows) < 2:
            return {}
        headers = [re.sub(r"\s*\d+m$", "", th.get_text(" ", strip=True)) for th in rows[0].find_all("th")]
        data = {}
        for row in rows[1:]:
            cells = row.find_all("td")
            if not cells:
                continue
            key = cells[0].get_text(strip=True).rstrip("+").strip()
            vals = [c.get_text(strip=True) for c in cells[1:]]
            if key:
                data[key] = dict(zip(headers[1:], vals))
        return data
    except Exception as e:
        logger.debug(f"Table extraction failed for {section_id}: {e}")
        return {}


def _annual_keys(row_data: Dict[str, str], n: int = N_YEARS) -> List[str]:
    """Last N annual keys, oldest first. Not only March: ABB closes in December."""
    from screener_deep import _YEAR_RE, year_index
    keys = sorted([k for k in row_data if _YEAR_RE.match(k)], key=year_index)
    return keys[-n:] if keys else []


def _year_values(row_data: Dict[str, str], keys: List[str]) -> List[Optional[float]]:
    """Return parsed values for each key."""
    return [_parse_number(row_data.get(k, '')) for k in keys]


def _latest(row_data: Dict[str, str]) -> Optional[float]:
    keys = _annual_keys(row_data, 1)
    return _parse_number(row_data[keys[0]]) if keys else None


def fetch_screener_page(symbol: str, company_name: str = ""):
    """Fetch Screener.in page. Returns (slug, BeautifulSoup)."""
    from bs4 import BeautifulSoup
    slug = _resolve_slug(symbol, company_name)
    if not slug:
        return None, None
    html = _screener_page(slug)
    return slug, BeautifulSoup(html, "lxml") if html else None


# Screener renders the peer table client-side from this endpoint, so the static
# page's <section id="peers"> is always empty — scraping it returned no peers and
# the memo fell back to LLM-recalled "approximate" figures.
_PEER_COLUMNS = {
    "CMP Rs.": "cmp", "P/E": "pe", "Mar Cap Rs.Cr.": "market_cap_cr",
    "Div Yld %": "div_yield_pct", "NP Qtr Rs.Cr.": "np_qtr_cr",
    "Qtr Profit Var %": "np_qtr_var_pct", "Sales Qtr Rs.Cr.": "sales_qtr_cr",
    "Qtr Sales Var %": "sales_qtr_var_pct", "ROCE %": "roce_pct",
}


def _company_slug(href: str) -> str:
    m = re.match(r"/company/([^/]+)/", href or "")
    return m.group(1).upper() if m else ""


def fetch_screener_peers(soup, borrower_slug: str = "", limit: int = 5) -> List[Dict[str, Any]]:
    """Peers from Screener's peer API. Each: {name, symbol, is_borrower, metrics}.
    The borrower's own row is kept (flagged) so tables compare like with like."""
    from bs4 import BeautifulSoup
    node = soup.find(attrs={"data-warehouse-id": True}) if soup else None
    if not node:
        return []
    try:
        resp = httpx.get(f"{SCREENER_BASE}/api/company/{node['data-warehouse-id']}/peers/",
                         headers=HEADERS, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        logger.warning(f"[Screener] peer fetch failed: {e}")
        return []
    rows = BeautifulSoup(resp.text, "html.parser").find_all("tr")
    if not rows:
        return []
    hdrs = [th.get_text(" ", strip=True) for th in rows[0].find_all("th")]
    borrower = (borrower_slug or "").upper()
    peers: List[Dict[str, Any]] = []
    for row in rows[1:]:
        cells = row.find_all("td")
        if len(cells) != len(hdrs):
            continue  # median/summary rows
        rec = {h: c for h, c in zip(hdrs, cells)}
        name_cell = rec.get("Name") or rec.get("Company")
        if name_cell is None:
            continue
        link = name_cell.find("a")
        symbol = _company_slug(link.get("href") if link else "")
        metrics = {key: _parse_number(rec[h].get_text(strip=True))
                   for h, key in _PEER_COLUMNS.items() if h in rec}
        peers.append({
            "name": name_cell.get_text(" ", strip=True),
            "symbol": symbol,
            "is_borrower": bool(borrower) and symbol == borrower,
            "metrics": metrics,
        })
    others = [p for p in peers if not p["is_borrower"]][:limit]
    return [p for p in peers if p["is_borrower"]] + others


def screener_annual_reports(soup, n: int = 3) -> List[Dict[str, str]]:
    """Latest annual-report filings linked from Screener's Documents section
    (PDFs hosted on bseindia.com). [{fiscal_year, title, url}]"""
    out: List[Dict[str, str]] = []
    docs = soup.find("section", id="documents") if soup else None
    if not docs:
        return out
    for a in docs.select(".annual-reports a"):
        href = a.get("href") or ""
        title = a.get_text(" ", strip=True)
        m = re.search(r"(20\d{2})", title)
        if not href.startswith("http") or not m:
            continue
        out.append({"fiscal_year": f"FY{m.group(1)}", "title": f"Annual Report {m.group(1)}", "url": href})
        if len(out) >= n:
            break
    return out


def fetch_screener_financials(symbol: str, company_name: str = "") -> dict:
    """
    Fetch 3-year financial statements from Screener.in.
    Returns rich structured data: P&L, BS, CF (3 years each), ratios, shareholding,
    company background, key points, management, credit ratings, industry context.
    """
    slug, soup = fetch_screener_page(symbol, company_name)
    if not soup:
        return {}

    url = f"{SCREENER_BASE}/company/{slug}/"
    logger.info(f"[Screener] Extracting 3-year financials from {url}")

    listed_name = _page_company(soup)

    # ── Extract all financial tables ──────────────────────────────────────
    pl_tbl  = _extract_table_section(soup, "profit-loss")
    bs_tbl  = _extract_table_section(soup, "balance-sheet")
    cf_tbl  = _extract_table_section(soup, "cash-flow")
    rat_tbl = _extract_table_section(soup, "ratios")
    sh_tbl  = _extract_table_section(soup, "shareholding")

    # ── Year labels (last 3 annual years) ─────────────────────────────────
    rev_row   = pl_tbl.get("Sales", pl_tbl.get("Revenue", {}))
    year_keys = _annual_keys(rev_row, N_YEARS)           # e.g. ["Mar 2023", "Mar 2024", "Mar 2025"]
    y1, y2, y3 = (year_keys[0] if len(year_keys) > 0 else "FY-3",
                  year_keys[1] if len(year_keys) > 1 else "FY-2",
                  year_keys[2] if len(year_keys) > 2 else "FY-1")
    current_year  = y3
    previous_year = y2

    def _ys(row_key: str) -> List[Optional[float]]:
        return _year_values(pl_tbl.get(row_key, {}), year_keys)

    def _ys_bs(row_key: str) -> List[Optional[float]]:
        return _year_values(bs_tbl.get(row_key, {}), year_keys)

    def _ys_cf(row_key: str) -> List[Optional[float]]:
        return _year_values(cf_tbl.get(row_key, {}), year_keys)

    def _ys_rat(row_key: str) -> List[Optional[float]]:
        return _year_values(rat_tbl.get(row_key, {}), year_keys)

    # ── P&L multi-year ─────────────────────────────────────────────────────
    revenue      = _year_values(rev_row, year_keys)   # lenders report "Revenue"
    expenses     = _ys("Expenses")
    ebitda       = _ys("Operating Profit")
    opm_pct      = _ys("OPM %")
    other_income = _ys("Other Income")
    interest     = _ys("Interest")
    depreciation = _ys("Depreciation")
    pbt          = _ys("Profit before tax")
    pat          = _ys("Net Profit")
    eps          = _ys("EPS in Rs")

    # Safety net: if Net Profit is still missing/non-numeric, derive it from PBT.
    derived_fields: Dict[str, str] = {}
    if (not pat) or (not isinstance(pat[-1], (int, float))):
        _latest_pbt = pbt[-1] if (pbt and isinstance(pbt[-1], (int, float))) else None
        _derived = derive_pat(pbt=_latest_pbt)
        if _derived is not None:
            pat = (pat if isinstance(pat, list) else []) + [round(_derived)]
            derived_fields["pat"] = "derived from PBT x (1 - 25% tax)"

    # ── Balance sheet multi-year ───────────────────────────────────────────
    equity_cap   = _ys_bs("Equity Capital")
    reserves     = _ys_bs("Reserves")
    borrowings   = _ys_bs("Borrowings" if "Borrowings" in bs_tbl else "Borrowing")
    other_liab   = _ys_bs("Other Liabilities")
    total_liab   = _ys_bs("Total Liabilities")
    fixed_assets = _ys_bs("Fixed Assets")
    cwip         = _ys_bs("CWIP")
    investments  = _ys_bs("Investments")
    other_assets = _ys_bs("Other Assets")
    total_assets = _ys_bs("Total Assets")

    def _sum(a, b):
        """Sum two optional-float lists element-wise."""
        return [((_a or 0) + (_b or 0)) if (_a is not None or _b is not None) else None
                for _a, _b in zip(a, b)]

    total_equity = _sum(equity_cap, reserves)

    # Current year (index -1) values for summary fields
    def last(lst): return lst[-1] if lst else None

    # ── Cash flow multi-year ───────────────────────────────────────────────
    cfo  = _ys_cf("Cash from Operating Activity")
    cfi  = _ys_cf("Cash from Investing Activity")
    cff  = _ys_cf("Cash from Financing Activity")
    # Screener has no real "Free Cash Flow" row; derive FCF = OCF + net investing
    # (investing is negative). Per-year, sign-preserving.
    if cfo and cfi and len(cfo) == len(cfi):
        fcf = [round(o + i) for o, i in zip(cfo, cfi)]
    else:
        fcf = _ys_cf("Free Cash Flow")

    # ── Ratios multi-year ──────────────────────────────────────────────────
    roce_series     = _ys_rat("ROCE %")
    debtor_days     = _latest(rat_tbl.get("Debtor Days", {}))
    inventory_days  = _latest(rat_tbl.get("Inventory Days", {}))
    payable_days    = _latest(rat_tbl.get("Days Payable", {}))
    wc_days         = _latest(rat_tbl.get("Working Capital Days", {}))
    cfo_op_ratio    = [_parse_number(rat_tbl.get("CFO/OP", {}).get(k)) for k in year_keys]

    # Compounded growth rates
    def _span(n_points):  # by date: a missing year must not shorten the period
        return years_between(year_keys[0], year_keys[n_points - 1]) or n_points - 1

    rev_cagr_3y = None
    if revenue and len(revenue) >= 2 and revenue[0] and revenue[-1] and revenue[0] > 0:
        n_years = _span(len(revenue))
        rev_cagr_3y = round(((revenue[-1] / revenue[0]) ** (1 / n_years) - 1) * 100, 1)

    pat_cagr_3y = None
    if pat and len(pat) >= 2 and pat[0] and pat[-1] and pat[0] > 0 and pat[-1] > 0 and pat[0] > 0:
        n_years = _span(len(pat))
        try:
            pat_cagr_3y = round(((pat[-1] / pat[0]) ** (1 / n_years) - 1) * 100, 1)
        except Exception:
            pass

    # ── Top-level key metrics ──────────────────────────────────────────────
    top_metrics = {}
    top_ratios = soup.find(id="top-ratios")
    if top_ratios:
        text = top_ratios.get_text(separator=" ", strip=True)
        patterns = [
            (r'Market Cap.*?₹\s*([\d,]+(?:\.\d+)?)', "market_cap_cr"),
            (r'Stock P/E\s+([\d.]+)',                 "pe_ratio"),
            (r'Book Value.*?₹\s*([\d,]+(?:\.\d+)?)', "book_value"),
            (r'ROCE\s+([\d.]+)',                      "roce"),
            (r'ROE\s+([\d.]+)',                       "roe"),
            (r'Dividend Yield\s+([\d.]+)',             "dividend_yield"),
        ]
        for pattern, key in patterns:
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                top_metrics[key] = float(m.group(1).replace(",", ""))
        # Current price
        for li in top_ratios.find_all("li"):
            t = li.get_text(separator=" ", strip=True)
            m = re.search(r'Current Price.*?₹\s*([\d,]+(?:\.\d+)?)', t)
            if m: top_metrics["current_price"] = float(m.group(1).replace(",", ""))
            m = re.search(r'High / Low.*?₹\s*([\d,]+(?:\.\d+)?)\s*/\s*([\d,]+(?:\.\d+)?)', t)
            if m:
                top_metrics["week_52_high"] = float(m.group(1).replace(",", ""))
                top_metrics["week_52_low"]  = float(m.group(2).replace(",", ""))

    # ── Company background ─────────────────────────────────────────────────
    about_text = ""
    key_points = []

    # Try multiple selectors for the about/description
    for sel in [{"id": "company-info"}, {"class": "about"}, {"id": "about"}]:
        node = soup.find(**{"attrs": sel} if "class" in sel else sel)
        if node:
            about_text = node.get_text(separator=" ", strip=True)[:800]
            break
    if not about_text:
        m = re.search(r'(Incorporated in[^.]+\.[^.]+\.)', soup.get_text(separator=" "), re.IGNORECASE)
        if m:
            about_text = m.group(1).strip()

    # Key Points section
    kp_section = soup.find(id="key-points") or soup.find(class_="key-points")
    if kp_section:
        for li in kp_section.find_all("li")[:8]:
            t = li.get_text(strip=True)
            if t and len(t) > 10:
                key_points.append(t)
    # Also check Pros/Cons
    pros_section = soup.find(class_="pros") or soup.find(id="pros")
    if pros_section:
        for li in pros_section.find_all("li")[:4]:
            t = li.get_text(strip=True)
            if t: key_points.append("✓ " + t)
    cons_section = soup.find(class_="cons") or soup.find(id="cons")
    if cons_section:
        for li in cons_section.find_all("li")[:4]:
            t = li.get_text(strip=True)
            if t: key_points.append("✗ " + t)

    # ── Shareholding ───────────────────────────────────────────────────────
    promoter_holding = None
    promoter_trend = []
    if "Promoters" in sh_tbl:
        vals = sh_tbl["Promoters"]
        # Latest quarterly value
        # Page order is oldest first; sorting the labels put "Sep 2025" after "Dec 2025".
        all_keys = list(vals)[-4:]
        if all_keys:
            promoter_holding = _parse_number(vals[all_keys[-1]])
        promoter_trend = [{"period": k, "pct": _parse_number(vals[k])} for k in all_keys]

    fiis_holding = None
    if "FIIs" in sh_tbl:
        vals = sh_tbl["FIIs"]
        latest_key = list(vals)[-1] if vals else None
        if latest_key:
            fiis_holding = _parse_number(vals[latest_key])

    # ── Credit ratings ─────────────────────────────────────────────────────
    credit_ratings = []
    docs_section = soup.find("section", id="documents")
    if docs_section:
        rating_items = docs_section.find_all(
            lambda tag: tag.name and "rating" in tag.get_text(separator=" ", strip=True).lower()
        )
        for item in rating_items[:5]:
            text = item.get_text(separator=" | ", strip=True)
            if len(text) > 10:
                credit_ratings.append(text[:150])

    # Annual report links
    annual_report_links = []
    if docs_section:
        for a in docs_section.find_all("a", href=True):
            text = a.get_text(strip=True)
            href = a["href"]
            if re.search(r'financial year|annual report', text, re.IGNORECASE) or "bse" in href.lower():
                annual_report_links.append({"text": text, "url": href})

    # ── Concall highlights ─────────────────────────────────────────────────
    recent_announcements = []
    for tag in soup.find_all(string=re.compile(r'Q\d+FY\d+|Revenue Rs|PAT Rs|EBITDA', re.IGNORECASE))[:3]:
        t = tag.strip()[:200]
        if len(t) > 20:
            recent_announcements.append(t)

    # ── Deep spread (consolidated + schedules + quarters) for the detailed CAM ─
    deep: Dict[str, Any] = {}
    try:
        from screener_deep import fetch_deep
        deep = fetch_deep(slug, _screener_page(slug))
    except SourceBusy:
        raise  # half a spread gives wrong ratios; the RM is asked to retry
    except Exception as e:  # noqa: BLE001 — enrichment only
        logger.warning(f"[Screener] deep fetch failed for {slug}: {e}")

    # ── Peer comparison + annual-report links ──────────────────────────────
    peers = fetch_screener_peers(soup, slug)
    annual_reports = screener_annual_reports(soup)

    # ── Build finalized schema ─────────────────────────────────────────────
    logger.info(
        f"[Screener] {symbol} | Years: {year_keys} | "
        f"Revenue: {revenue} | PAT: {pat} | Debt: {borrowings}"
    )

    return {
        "source": "screener",
        "screener_url": url,
        "derived_fields": derived_fields,   # provenance: which figures were derived, not scraped

        # ── Company profile ────────────────────────────────────────────────
        "company_info": {
            "name": company_name or listed_name or symbol,
            "listed_name": listed_name,   # whose accounts these are — compared with the borrower
            "symbol": slug,
            "financial_year": current_year,
            "previous_year": previous_year,
            "about": about_text,
            "industry": deep.get("industry") or None,
            "key_points": key_points[:10],
            "recent_announcements": recent_announcements,
            "promoter_holding": promoter_holding,
            "promoter_trend": promoter_trend,
            "fiis_holding": fiis_holding,
            "market_cap_cr": top_metrics.get("market_cap_cr"),
            "current_price": top_metrics.get("current_price"),
            "week_52_high": top_metrics.get("week_52_high"),
            "week_52_low": top_metrics.get("week_52_low"),
            "book_value": top_metrics.get("book_value"),
            "pe_ratio": top_metrics.get("pe_ratio"),
            "dividend_yield": top_metrics.get("dividend_yield"),
            "credit_ratings": credit_ratings[:4],
            "annual_report_links": annual_report_links[:5],
        },

        # ── 3-year P&L (arrays aligned to year_keys) ──────────────────────
        "profit_loss": {
            "years": year_keys,
            "revenue":      revenue,
            "expenses":     expenses,
            "ebitda":       ebitda,
            "opm_pct":      opm_pct,
            "other_income": other_income,
            "interest":     interest,
            "depreciation": depreciation,
            "pbt":          pbt,
            "pat":          pat,
            "eps":          eps,
            "rev_cagr_3y":  rev_cagr_3y,
            "pat_cagr_3y":  pat_cagr_3y,
            # Backward-compat scalar aliases (latest + prior, distinct from array fields above)
            "revenue_from_operations":   {"current": last(revenue),  "previous": revenue[-2] if len(revenue) > 1 else None},
            "ebitda_summary":            {"current": last(ebitda),   "previous": ebitda[-2]  if len(ebitda)  > 1 else None},
            "profit_before_tax":         {"current": last(pbt),      "previous": pbt[-2]     if len(pbt)     > 1 else None},
            "profit_after_tax":        {"current": last(pat),     "previous": pat[-2]     if len(pat)     > 1 else None},
            "finance_costs":           {"current": last(interest),"previous": interest[-2] if len(interest)> 1 else None},
            "depreciation_amortization": {"current": last(depreciation), "previous": None},
        },

        # ── 3-year Balance Sheet ───────────────────────────────────────────
        "balance_sheet": {
            "years": year_keys,
            "equity_capital":  equity_cap,
            "reserves":        reserves,
            "total_equity":    total_equity,
            "borrowings":      borrowings,
            "other_liabilities": other_liab,
            "total_liabilities": total_liab,
            "fixed_assets":    fixed_assets,
            "cwip":            cwip,
            "investments":     investments,
            "other_assets":    other_assets,
            "total_assets":    total_assets,
            # Nested schema for memo builder / ratios
            "current_year": current_year,
            "assets": {
                "total_assets": last(total_assets),
                "current_assets": {
                    "total_current_assets": (last(total_assets) or 0) - (last(fixed_assets) or 0) - (last(cwip) or 0) - (last(investments) or 0),
                    "inventories": {"total": None},
                    "trade_receivables": {"total": None},
                    "cash_and_bank": None,
                },
                "non_current_assets": {
                    "property_plant_equipment": last(fixed_assets),
                    "capital_wip": last(cwip),
                    "investments": last(investments),
                    "total_non_current_assets": (last(fixed_assets) or 0) + (last(cwip) or 0) + (last(investments) or 0),
                },
            },
            "liabilities": {
                "current_liabilities": {
                    "short_term_borrowings": None,
                    "trade_payables": {"total": None},
                    "total_current_liabilities": None,
                },
                "non_current_liabilities": {
                    "long_term_borrowings": last(borrowings),
                    "total_non_current_liabilities": last(borrowings),
                },
                "total_liabilities": last(total_liab),
            },
            "equity": {
                "share_capital": last(equity_cap),
                "reserves_surplus": last(reserves),
                "total_equity": last(total_equity),
            },
        },

        # ── 3-year Cash Flow ───────────────────────────────────────────────
        "cash_flow": {
            "years": year_keys,
            "operating":  cfo,
            "investing":  cfi,
            "financing":  cff,
            "free_cash_flow": fcf,
            "cfo_op_ratio": cfo_op_ratio,
            # Scalar aliases
            "operating_activities": last(cfo),
            "investing_activities": last(cfi),
            "financing_activities": last(cff),
            "net_change_in_cash": sum(x or 0 for x in [last(cfo), last(cfi), last(cff)]),
        },

        # ── Ratios ─────────────────────────────────────────────────────────
        "key_ratios_from_screener": {
            "roce_pct":         last(roce_series),
            "roce_series":      [{"year": y, "roce": v} for y, v in zip(year_keys, roce_series)],
            "roe_pct":          top_metrics.get("roe"),
            "debtor_days":      debtor_days,
            "inventory_days":   inventory_days,
            "payable_days":     payable_days,
            "working_capital_days": wc_days,
            "total_debt":       last(borrowings),
            "total_equity":     last(total_equity),
            "debt_equity_ratio": round(last(borrowings) / last(total_equity), 2)
                                  if last(total_equity) and last(borrowings) else None,
            "interest_coverage": round((last(ebitda) or 0) / last(interest), 2)
                                  if last(interest) and last(interest) > 0 and last(ebitda) else None,
        },

        # ── Historical series (5 years for trend chart) ────────────────────
        "historical_trends": {
            "revenue":  [{"year": k, "value": _parse_number(rev_row.get(k))}
                         for k in _annual_keys(rev_row, 5)],
            "pat":      [{"year": k, "value": _parse_number(pl_tbl.get("Net Profit", {}).get(k))}
                         for k in _annual_keys(rev_row, 5)],
            "debt":     [{"year": k, "value": _parse_number((bs_tbl.get("Borrowings") or bs_tbl.get("Borrowing") or {}).get(k))}
                         for k in _annual_keys(rev_row, 5)],
            "roce":     [{"year": k, "value": _parse_number(rat_tbl.get("ROCE %", {}).get(k))}
                         for k in _annual_keys(rev_row, 5)],
        },

        # ── Shareholding ───────────────────────────────────────────────────
        "shareholding": {
            "promoter_holding_pct": promoter_holding,
            "promoter_trend": promoter_trend,
            "fiis_holding_pct": fiis_holding,
        },

        "peers": peers,
        "annual_reports": annual_reports,
        "deep": deep,
    }


def fetch_screener_data(symbol: str, company_name: str = "") -> dict:
    """Lightweight backward-compatible wrapper."""
    slug, soup = fetch_screener_page(symbol, company_name)
    if not soup:
        return {}
    url = f"{SCREENER_BASE}/company/{slug}/"
    data = {"screener_url": url, "slug": slug}
    sh = _extract_table_section(soup, "shareholding")
    if "Promoters" in sh:
        vals = sh["Promoters"]
        if vals:
            data["promoter_holding"] = _parse_number(list(vals.values())[-1])
    top = soup.find(id="top-ratios")
    if top:
        text = top.get_text(separator=" ", strip=True)
        for pattern, key in [(r'Market Cap.*?₹\s*([\d,]+)', "market_cap_cr"),
                         (r'Stock P/E\s+([\d.]+)', "pe_ratio"),
                         (r'ROCE\s+([\d.]+)', "roce")]:
            m = re.search(pattern, text, re.IGNORECASE)
            if m: data[key] = float(m.group(1).replace(",", ""))
    peers = []
    peers_section = soup.find("section", id="peers")
    if peers_section:
        table = peers_section.find("table")
        if table:
            rows = table.find_all("tr")
            if rows:
                hdrs = [th.get_text(strip=True) for th in rows[0].find_all("th")]
                for row in rows[1:6]:
                    cells = [td.get_text(strip=True) for td in row.find_all("td")]
                    if cells and len(cells) >= 3:
                        peers.append({hdrs[i]: cells[i] for i in range(min(len(hdrs), len(cells)))})
    data["peers"] = peers
    return data


# ── BSE annual report download ────────────────────────────────────────────────

def _get_bse_code(symbol: str) -> Optional[str]:
    try:
        resp = httpx.get(
            "https://api.bseindia.com/BseIndiaAPI/api/listofscripData/w",
            params={"Group": "", "Scripcode": "", "industry": "", "segment": "Equity", "status": "Active"},
            headers={**HEADERS, "Referer": "https://www.bseindia.com/"},
            timeout=10,
        )
        resp.raise_for_status()
        for item in resp.json().get("Table", []):
            if symbol.upper() in item.get("short_name", "").upper() or symbol.upper() in item.get("Issuer_Name", "").upper():
                return str(item.get("SCRIP_CD", ""))
    except Exception as e:
        logger.debug(f"BSE code lookup failed: {e}")
    return None


def fetch_bse_annual_report(symbol: str, company_name: str = "") -> Optional[str]:
    bse_code = _get_bse_code(symbol)
    if not bse_code:
        return None
    try:
        resp = httpx.get(
            "https://api.bseindia.com/BseIndiaAPI/api/AnnualReports/w",
            params={"scripcode": bse_code, "type": "Company"},
            headers={**HEADERS, "Referer": "https://www.bseindia.com/"},
            timeout=10,
        )
        resp.raise_for_status()
        filings = resp.json()
        reports = filings if isinstance(filings, list) else filings.get("Table", [])
        if not reports:
            return None
        latest = sorted(reports, key=lambda x: x.get("NEWDTE", ""), reverse=True)[0]
        pdf_url = latest.get("FILINGURL") or latest.get("PDFURL") or latest.get("pdf_url")
        if not pdf_url:
            return None
        if not pdf_url.startswith("http"):
            pdf_url = "https://www.bseindia.com" + pdf_url
        pdf_resp = httpx.get(pdf_url, headers=HEADERS, timeout=60, follow_redirects=True)
        pdf_resp.raise_for_status()
        if len(pdf_resp.content) < 10000:
            return None
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
        tmp.write(pdf_resp.content)
        tmp.close()
        logger.info(f"Downloaded annual report: {tmp.name} ({len(pdf_resp.content)//1024} KB)")
        return tmp.name
    except Exception as e:
        logger.warning(f"BSE annual report download failed: {e}")
        return None


def fetch_bse_annual_reports_multi(symbol: str, company_name: str = "", n_years: int = 3) -> list:
    """
    Fetch last n_years annual report PDFs from BSE for a listed company.
    Falls back to IR website DDG search if BSE returns fewer than requested.
    Returns list of {fiscal_year, pdf_path, size_kb, source} dicts.
    """
    results = []
    bse_code = _get_bse_code(symbol)

    # ── BSE path ──────────────────────────────────────────────────────────────
    if bse_code:
        try:
            resp = httpx.get(
                "https://api.bseindia.com/BseIndiaAPI/api/AnnualReports/w",
                params={"scripcode": bse_code, "type": "Company"},
                headers={**HEADERS, "Referer": "https://www.bseindia.com/"},
                timeout=10,
            )
            resp.raise_for_status()
            filings = resp.json()
            reports = filings if isinstance(filings, list) else filings.get("Table", [])
            reports = sorted(reports, key=lambda x: x.get("NEWDTE", ""), reverse=True)

            for rpt in reports[:n_years]:
                pdf_url = rpt.get("FILINGURL") or rpt.get("PDFURL") or rpt.get("pdf_url")
                if not pdf_url:
                    continue
                if not pdf_url.startswith("http"):
                    pdf_url = "https://www.bseindia.com" + pdf_url
                try:
                    pdf_resp = httpx.get(pdf_url, headers=HEADERS, timeout=120, follow_redirects=True)
                    pdf_resp.raise_for_status()
                    if len(pdf_resp.content) < 10000:
                        continue
                    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
                    tmp.write(pdf_resp.content)
                    tmp.close()
                    # Extract fiscal year from date string e.g. "31/03/2024" → "FY2024"
                    date_str = rpt.get("NEWDTE", "")
                    year = ""
                    if date_str:
                        parts = date_str.replace("-", "/").split("/")
                        for p in parts:
                            if len(p) == 4 and p.isdigit():
                                year = f"FY{p}"
                                break
                    results.append({
                        "fiscal_year": year or f"FY{2025 - len(results)}",
                        "pdf_path": tmp.name,
                        "size_kb": len(pdf_resp.content) // 1024,
                        "source": "bse",
                    })
                    logger.info(f"Downloaded BSE annual report {year}: {tmp.name}")
                except Exception as e:
                    logger.warning(f"Failed to download BSE report: {e}")
                    continue
        except Exception as e:
            logger.warning(f"BSE annual reports fetch failed: {e}")

    # ── IR website DDG fallback ───────────────────────────────────────────────
    if len(results) < n_years:
        needed = n_years - len(results)
        try:
            from ddgs import DDGS
            query = f'"{company_name or symbol}" annual report filetype:pdf investor relations'
            with DDGS() as ddgs:
                hits = list(ddgs.text(query, max_results=10))
            pdf_urls = [h.get("href", "") for h in hits if h.get("href", "").lower().endswith(".pdf")]
            existing_years = {r["fiscal_year"] for r in results}
            current_year = 2024  # start one below current year for DDG-found older reports
            for pdf_url in pdf_urls[:needed]:
                try:
                    pdf_resp = httpx.get(pdf_url, headers=HEADERS, timeout=120, follow_redirects=True)
                    pdf_resp.raise_for_status()
                    if len(pdf_resp.content) < 10000:
                        continue
                    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
                    tmp.write(pdf_resp.content)
                    tmp.close()
                    while f"FY{current_year}" in existing_years:
                        current_year -= 1
                    year = f"FY{current_year}"
                    existing_years.add(year)
                    current_year -= 1
                    results.append({
                        "fiscal_year": year,
                        "pdf_path": tmp.name,
                        "size_kb": len(pdf_resp.content) // 1024,
                        "source": "ir_website",
                        "source_url": pdf_url,
                    })
                    logger.info(f"Downloaded IR website report {year}: {tmp.name}")
                except Exception as e:
                    logger.warning(f"IR website PDF download failed: {e}")
                    continue
        except Exception as e:
            logger.warning(f"IR website fallback failed: {e}")

    return results


# ── Main entry point ──────────────────────────────────────────────────────────

def fetch_all_public_data(symbol: str, company_name: str = "", industry: str = "",
                          with_annual_report: bool = False) -> dict:
    logger.info(f"[PublicData] Fetching data for symbol={symbol} company={company_name}")
    result = {
        "symbol": symbol, "is_listed": False,
        "stock": {}, "screener": {}, "screener_financials": {},
        "peers": [], "annual_report_path": None, "error": None,
    }
    stock = fetch_stock_quote(symbol)
    if stock and stock.get("price"):
        result["stock"] = stock
        result["is_listed"] = True

    screener_fin = fetch_screener_financials(symbol, company_name)
    if screener_fin:
        raw_peers = screener_fin.pop("peers", [])
        # Borrower's own row → kept with its financials so the memo's peer table
        # compares like-for-like figures; the rest become Data Room peer chips
        # (pre-confirmed, the RM can untick them).
        self_row = next((p for p in raw_peers if p.get("is_borrower")), None)
        if self_row:
            screener_fin["peer_self_metrics"] = self_row.get("metrics", {})
        peers = [
            {"name": p["name"], "symbol": p.get("symbol"), "confirmed": True,
             "suggested": False, "screenerData": p.get("metrics", {})}
            for p in raw_peers if not p.get("is_borrower")
        ]
        result["screener"] = {
            "screener_url": screener_fin.get("screener_url"),
            "promoter_holding": screener_fin.get("company_info", {}).get("promoter_holding"),
            "market_cap_cr": screener_fin.get("company_info", {}).get("market_cap_cr"),
            "pe_ratio": screener_fin.get("company_info", {}).get("pe_ratio"),
            "roce": screener_fin.get("key_ratios_from_screener", {}).get("roce_pct"),
            "roe": screener_fin.get("key_ratios_from_screener", {}).get("roe_pct"),
        }
        result["screener_financials"] = screener_fin
        result["peers"] = peers
        result["is_listed"] = True

    # 15-20 MB; the caller must delete the file, so only fetch it when it is used.
    ar_path = fetch_bse_annual_report(symbol, company_name) if with_annual_report else None
    if ar_path:
        result["annual_report_path"] = ar_path
        result["is_listed"] = True

    return result
