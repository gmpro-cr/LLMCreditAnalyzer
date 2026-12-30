"""
CreditGuard AI — Python Analysis Service
FastAPI backend: PDF extraction, ratio computation, CAM memo generation, Word export.
"""
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
import tempfile
import os
import re as _re_mod
import asyncio
import json
import logging
import httpx
from dotenv import load_dotenv

from extractor import extract_financials_multi_pass, extract_excel_cma
from ratios import calculate_ratios, evaluate_covenants
from memo import generate_cam_memo, export_to_docx
from researcher import run_research
from public_data import SourceBusy, ensure_listed_name, fetch_all_public_data, fetch_stock_quote, fetch_screener_financials, fetch_bse_annual_reports_multi
from cam_sections import generate_cam_sections, _llm
from risk_flags import generate_risk_flags
from bank_statement import analyze_bank_statement, export_to_excel
from gst_returns import analyze_gst_returns, build_template as build_gst_template
from validators import data_quality_report, apply_data_quality, apply_figure_audit
from credit_score import compute_scorecard, format_scorecard_md

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Internal shared-secret auth ─────────────────────────────────────────────
# This engine is only meant to be called by the Express API server. When
# INTERNAL_API_TOKEN is set (production), every request except the public
# liveness probes must carry a matching X-Internal-Token header. Left unset in
# local dev, the check is skipped.
INTERNAL_API_TOKEN = os.getenv("INTERNAL_API_TOKEN", "")
_PUBLIC_PATHS = {"/health", "/", "/docs", "/openapi.json", "/redoc"}


async def verify_internal_token(request: Request) -> None:
    if request.method == "OPTIONS" or request.url.path in _PUBLIC_PATHS:
        return
    if not INTERNAL_API_TOKEN:
        return  # not configured (local dev)
    if request.headers.get("x-internal-token", "") != INTERNAL_API_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")


app = FastAPI(
    title="CreditGuard AI Analysis Service",
    version="1.0.0",
    dependencies=[Depends(verify_internal_token)],
)

# CORS allowlist is environment-driven. CORS_ORIGINS is a comma-separated exact
# list; CORS_ORIGIN_REGEX matches deploy preview domains. Set CORS_ORIGIN_REGEX
# to your project's own preview pattern in production rather than all *.vercel.app.
# Note: allow_origins does not glob — that is what the regex is for.
_default_origins = "http://localhost:3000,http://localhost:3001,http://localhost:5173,http://127.0.0.1:5173"
cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", _default_origins).split(",") if o.strip()]
cors_origin_regex = os.getenv("CORS_ORIGIN_REGEX", r"https://.*\.vercel\.app")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB cap — uploads are read fully into memory


def _check_upload_size(content: bytes) -> None:
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File too large — maximum size is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")


# ── Request models (replace untyped `data: dict` bodies) ────────────────────
from typing import Any, List, Optional, Union  # noqa: E402


class FetchAnnualReportsRequest(BaseModel):
    symbol: str = Field(default="", max_length=20)
    company_name: str = Field(default="", max_length=200)


class PublicMemoRequest(BaseModel):
    symbol: str = Field(default="", max_length=20)
    company_name: str = Field(default="", max_length=200)
    industry: str = Field(default="Manufacturing", max_length=100)


class ResearchRequest(BaseModel):
    company_name: str = Field(default="", max_length=200)
    industry: str = Field(default="", max_length=100)
    sector: str = Field(default="Manufacturing", max_length=100)
    symbol: str = Field(default="", max_length=20)
    # False when the case already holds statements, so research adds news only.
    fetch_financials: bool = True
    financials_snapshot: dict = Field(default_factory=dict)


class GenerateMemoRequest(BaseModel):
    financials: dict = Field(default_factory=dict)
    ratios: dict = Field(default_factory=dict)
    company_name: str = Field(default="Unknown Borrower", max_length=200)
    covenants: list = Field(default_factory=list)
    research_brief: str = ""


class DraftSectionsRequest(BaseModel):
    financials: dict = Field(default_factory=dict)
    ratios: dict = Field(default_factory=dict)
    company_name: str = Field(default="Unknown Borrower", max_length=200)
    research_brief: str = ""
    # One section key or a list of them: redraft only those (retry after a partial failure).
    regenerate: Optional[Union[str, List[str]]] = None
    peers: list = Field(default_factory=list)
    # {"type": "term_loan", "amount_inr": 10000000} — the case's own facility, so
    # the memo can't drift to a different type or scale (it did: ₹1 Cr → "₹1,000 Cr").
    facility: dict = Field(default_factory=dict)
    # Detailed CAM (v2) inputs — used when financials carries the deep spread.
    rm_inputs: dict = Field(default_factory=dict)
    annual_report: dict = Field(default_factory=dict)
    group_structure: dict = Field(default_factory=dict)
    sector: str = Field(default="", max_length=100)


class AnalyseAnnualReportRequest(BaseModel):
    url: str = Field(max_length=1000)
    company_name: str = Field(default="", max_length=200)
    promoter_holding_pct: Optional[float] = None


class ExportDocxRequest(BaseModel):
    memo_content: str = ""
    company_name: str = Field(default="Borrower", max_length=200)


class ExportPdfRequest(BaseModel):
    memo_content: str = ""
    company_name: str = Field(default="Borrower", max_length=200)
    sections: dict = Field(default_factory=dict)


class EvaluateCovenantsRequest(BaseModel):
    ratios: dict = Field(default_factory=dict)
    covenants: list = Field(default_factory=list)


class RiskFlagsRequest(BaseModel):
    ratios: dict = Field(default_factory=dict)
    financials: dict = Field(default_factory=dict)


@app.get("/health")
def health():
    extraction = os.getenv("EXTRACTION_PROVIDER", "gemini")
    memo = os.getenv("MEMO_PROVIDER", "gemini")
    model = os.getenv("OLLAMA_MODEL", "")
    from llm_providers import configured
    return {"status": "healthy", "extraction_provider": extraction, "memo_provider": memo, "ollama_model": model,
            "fallback_providers": configured()}


@app.post("/extract")
async def extract(
    file: UploadFile = File(...),
    company_name: str = Form(default=""),
):
    fname = (file.filename or "").lower()
    is_pdf   = fname.endswith(".pdf")
    is_excel = fname.endswith(".xlsx") or fname.endswith(".xls")

    if not is_pdf and not is_excel:
        raise HTTPException(400, "Only PDF and Excel (.xlsx) files are supported")

    content = await file.read()
    if len(content) < 100:
        raise HTTPException(400, "File too small — upload a valid financial document")
    _check_upload_size(content)

    logger.info(f"Extracting: {file.filename} ({len(content)/1024/1024:.1f} MB) company={company_name!r}")

    suffix = ".pdf" if is_pdf else ".xlsx"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        if is_excel:

            financials = extract_excel_cma(tmp_path, company_name)
        else:
            financials = extract_financials_multi_pass(tmp_path, company_name)
        ratios = calculate_ratios(financials)
        logger.info(f"Extraction complete. Ratios computed: {list(ratios.keys())}")
        return {"financials": financials, "ratios": ratios, "company_name": company_name or financials.get("company_info", {}).get("name", "")}
    except Exception as e:
        logger.error(f"Extraction failed: {e}", exc_info=True)
        raise HTTPException(500, "Extraction failed. Please verify the document and try again.")
    finally:
        os.unlink(tmp_path)


@app.get("/search-companies")
async def search_companies(q: str = "", limit: int = 8):
    """
    Search for listed companies by name or symbol using Yahoo Finance.
    Returns structured list for the Add Borrower autocomplete dropdown.
    """
    if not q or len(q.strip()) < 2:
        return []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://query2.finance.yahoo.com/v1/finance/search",
                params={
                    "q": q.strip(),
                    "lang": "en-US",
                    "region": "IN",
                    "quotesCount": limit,
                    "newsCount": 0,
                    "enableFuzzyQuery": False,
                    "enableCb": False,
                },
                headers={"User-Agent": "Mozilla/5.0 (compatible; CreditGuardAI/1.0)"},
            )
        resp.raise_for_status()
        data = resp.json()
        results = []
        seen_symbols: set = set()
        for q_item in data.get("quotes", []):
            if q_item.get("quoteType") != "EQUITY":
                continue
            symbol = q_item.get("symbol", "")
            # Only include NSE (.NS) and BSE (.BO) Indian equities
            if not (symbol.endswith(".NS") or symbol.endswith(".BO")):
                continue
            clean_symbol = symbol.replace(".NS", "").replace(".BO", "")
            # Prefer .NS over .BO — skip .BO if we already have .NS
            if clean_symbol in seen_symbols:
                continue
            seen_symbols.add(clean_symbol)
            results.append({
                "symbol": clean_symbol,
                "full_symbol": symbol,
                "name": q_item.get("longname") or q_item.get("shortname") or clean_symbol,
                "exchange": "NSE" if symbol.endswith(".NS") else "BSE",
                "industry": q_item.get("industry") or q_item.get("sector") or "",
                "sector": q_item.get("sector") or "",
            })
        return results[:limit]
    except Exception as e:
        logger.warning(f"Company search failed: {e}")
        return []


class PublicDataRequest(BaseModel):
    symbol: str = Field(default="", max_length=20)
    company_name: str = Field(default="", max_length=200)
    industry: str = Field(default="Manufacturing", max_length=100)
    process_annual_report: bool = False


@app.post("/public-data/fetch")
async def fetch_public_data(data: PublicDataRequest):
    """
    Fetch all public data for a listed company: stock quote, Screener financials,
    peer comparison, and optionally download + process the latest annual report.
    """
    symbol       = data.symbol.strip().upper()
    company_name = data.company_name
    industry     = data.industry
    process_ar   = data.process_annual_report

    if not symbol and not company_name:
        raise HTTPException(400, "symbol or company_name is required")

    try:
        # Sync scraping (up to ~40 s): off the event loop, or /health stalls with it.
        pub = await asyncio.to_thread(fetch_all_public_data, symbol, company_name, industry, process_ar)

        result = {
            "symbol":              pub["symbol"],
            "is_listed":           pub["is_listed"],
            "stock":               pub["stock"],
            "screener":            pub["screener"],
            "screener_financials": pub.get("screener_financials", {}),
            "peers":               pub["peers"],
            "financials":          None,
            "ratios":              None,
            "memo_content":        None,
        }

        # Optionally process the downloaded annual report through the full pipeline
        ar_path = pub.get("annual_report_path")
        if process_ar and ar_path:
            try:
                financials   = extract_financials_multi_pass(ar_path, company_name)
                ratios       = calculate_ratios(financials)
                research     = run_research(company_name, industry)
                memo_content = generate_cam_memo(financials, ratios, company_name,
                                                  research_brief=research.get("brief", ""))
                result["financials"]   = financials
                result["ratios"]       = ratios
                result["memo_content"] = memo_content
            finally:
                try:
                    os.unlink(ar_path)
                except Exception:
                    pass

        return result
    except SourceBusy:
        raise HTTPException(503, "Screener is limiting requests right now. Try again in a minute.")
    except Exception as e:
        logger.error(f"Public data fetch failed: {e}", exc_info=True)
        raise HTTPException(500, "Public data fetch failed. Please try again.")


@app.get("/public-data/stock/{symbol}")
async def get_stock_quote(symbol: str):
    """Live stock quote for a symbol (NSE/BSE)."""
    try:
        quote = fetch_stock_quote(symbol)
        if not quote:
            raise HTTPException(404, f"No stock data found for {symbol}")
        return quote
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Stock quote failed: {e}", exc_info=True)
        raise HTTPException(500, "Could not fetch stock data.")


@app.post("/fetch-annual-reports")
async def fetch_annual_reports_endpoint(data: FetchAnnualReportsRequest):
    """
    Fetch last 3 annual report PDFs for a listed company (BSE → IR fallback).
    Extract financials from each PDF.
    Input: {symbol, company_name}
    Output: {reports: [{fiscal_year, size_kb, source, financials, ratios}], merged_financials, company_name}
    """
    symbol = data.symbol
    company_name = data.company_name
    if not symbol:
        raise HTTPException(400, "symbol is required")

    reports_meta = await asyncio.to_thread(fetch_bse_annual_reports_multi, symbol, company_name, 3)

    if not reports_meta:
        raise HTTPException(404, f"No annual reports found for {symbol}")

    results = []

    for meta in reports_meta:
        pdf_path = meta.get("pdf_path")
        if not pdf_path or not os.path.exists(pdf_path):
            continue
        try:
            financials = await asyncio.to_thread(extract_financials_multi_pass, pdf_path, company_name)
            ratios = calculate_ratios(financials)
            results.append({
                "fiscal_year": meta["fiscal_year"],
                "size_kb": meta["size_kb"],
                "source": meta["source"],
                "source_url": meta.get("source_url", ""),
                "financials": financials,
                "ratios": ratios,
            })
        except Exception as e:
            logger.warning(f"Extraction failed for {meta['fiscal_year']}: {e}")
            results.append({
                "fiscal_year": meta["fiscal_year"],
                "size_kb": meta["size_kb"],
                "source": meta["source"],
                "error": str(e),
            })
        finally:
            try:
                os.unlink(pdf_path)
            except Exception:
                pass

    # Build multi-year merged structure (Screener-compatible format)
    valid = sorted(
        [r for r in results if "financials" in r and "error" not in r],
        key=lambda x: x["fiscal_year"]
    )

    # Also try Screener for authoritative multi-year data
    screener_data: dict = {}
    try:
        screener_data = await asyncio.to_thread(fetch_screener_financials, symbol, company_name)
    except Exception as e:
        logger.warning(f"Screener fetch failed alongside PDF extraction: {e}")

    if screener_data and screener_data.get("profit_loss", {}).get("years"):
        # Screener has proper multi-year arrays — use as primary merged source
        merged = screener_data
        merged["source"] = "screener+pdf"
        # Overlay latest-year detailed data from PDF extraction (notes, WC, cash flow)
        if valid:
            latest_fin = valid[-1]["financials"]
            for key in ("notes_analysis", "cash_flow"):
                if latest_fin.get(key):
                    merged[key] = latest_fin[key]
    elif valid:
        # Build multi-year structure from PDF extractions
        years = [r["fiscal_year"] for r in valid]

        def _get_pl(r, *keys):
            d = r.get("financials", {}).get("profit_loss", {})
            for k in keys:
                if not isinstance(d, dict):
                    return None
                d = d.get(k)
            return d

        def _get_bs(r, *keys):
            d = r.get("financials", {}).get("balance_sheet", {})
            for k in keys:
                if not isinstance(d, dict):
                    return None
                d = d.get(k)
            return d

        revenue_arr = [
            _get_pl(r, "revenue", "revenue_from_operations") or _get_pl(r, "revenue", "total_income")
            for r in valid
        ]
        pat_arr = [_get_pl(r, "profit_metrics", "profit_after_tax") for r in valid]
        ebitda_arr = [_get_pl(r, "profit_metrics", "ebitda") for r in valid]
        pbt_arr = [_get_pl(r, "profit_metrics", "profit_before_tax") for r in valid]
        interest_arr = [_get_pl(r, "expenses", "finance_costs") for r in valid]
        dep_arr = [_get_pl(r, "expenses", "depreciation_amortization") for r in valid]
        total_assets_arr = [_get_bs(r, "assets", "total_assets") for r in valid]
        equity_arr = [_get_bs(r, "equity", "total_equity") for r in valid]
        borrowings_arr = [
            (_get_bs(r, "liabilities", "non_current_liabilities", "long_term_borrowings") or 0)
            + (_get_bs(r, "liabilities", "current_liabilities", "short_term_borrowings") or 0)
            for r in valid
        ]

        latest = valid[-1]["financials"]
        merged = {
            "source": "pdf_extraction",
            "company_info": latest.get("company_info", {}),
            "profit_loss": {
                "years": years,
                "revenue": revenue_arr,
                "pat": pat_arr,
                "ebitda": ebitda_arr,
                "pbt": pbt_arr,
                "interest": interest_arr,
                "depreciation": dep_arr,
                # Scalar aliases for backward compat
                "revenue_from_operations": {"current": revenue_arr[-1] if revenue_arr else None},
                "profit_after_tax": {"current": pat_arr[-1] if pat_arr else None},
                "finance_costs": {"current": interest_arr[-1] if interest_arr else None},
            },
            "balance_sheet": {
                "years": years,
                "total_assets": total_assets_arr,
                "borrowings": borrowings_arr,
                "total_equity": equity_arr,
                # Full latest-year nested structure for ratio calculations
                **{k: v for k, v in latest.get("balance_sheet", {}).items()
                   if k not in ("years", "total_assets", "borrowings", "total_equity")},
            },
            "cash_flow": latest.get("cash_flow", {}),
            "notes_analysis": latest.get("notes_analysis", {}),
        }
    else:
        merged = {}

    return {"reports": results, "merged_financials": merged, "company_name": company_name or symbol}


@app.post("/extract-organogram")
async def extract_organogram_endpoint(
    file: UploadFile = File(...),
    company_name: str = Form(default=""),
):
    """
    Extract group structure from an uploaded organogram image or PDF.
    Returns {ocr_text, entities, summary}
    """
    content = await file.read()
    _check_upload_size(content)
    fname = (file.filename or "").lower()
    suffix = ".pdf" if fname.endswith(".pdf") else ".png"

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        if suffix == ".pdf":
            financials = extract_financials_multi_pass(tmp_path, company_name)
            raw_text = str(financials)[:4000]
        else:
            try:
                import pytesseract
                from PIL import Image
                img = Image.open(tmp_path)
                raw_text = pytesseract.image_to_string(img)
            except ImportError:
                raw_text = f"[Image uploaded: {file.filename}. Install pytesseract for OCR.]"

        prompt = f"""Extract the group organogram / corporate structure from this text.
Return JSON with keys:
- "entities": list of {{"name": str, "type": "parent|subsidiary|associate|jv", "ownership_pct": number|null, "parent": str|null}}
- "summary": 2-3 sentence plain-English description of the group structure

Text:
{raw_text[:4000]}

Respond with only valid JSON."""

        llm_response = _llm(prompt)
        try:
            cleaned = llm_response.strip().strip("```json").strip("```").strip()
            parsed = json.loads(cleaned)
        except Exception:
            parsed = {"entities": [], "summary": llm_response[:500]}

        return {
            "ocr_text": raw_text[:3000],
            "entities": parsed.get("entities", []),
            "summary": parsed.get("summary", ""),
        }
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


@app.post("/public-data/generate-memo")
async def generate_memo_from_public_data(data: PublicMemoRequest):
    """
    Full auto-analysis for a listed company using only public data.
    Fetches Screener.in financials → computes ratios → runs web research → generates CAM memo.
    No PDF upload required. Input: {symbol, company_name, industry}
    """
    symbol       = data.symbol.strip().upper()
    company_name = data.company_name
    industry     = data.industry

    if not symbol and not company_name:
        raise HTTPException(400, "symbol or company_name is required")

    try:
        # Step 1: Fetch Screener financials (rich structured data)
        logger.info(f"[PublicMemo] Step 1: Fetching Screener data for {symbol or company_name}")
        screener_fin = fetch_screener_financials(symbol, company_name)
        if not screener_fin or not screener_fin.get("profit_loss", {}).get("revenue_from_operations", {}).get("current"):
            raise HTTPException(404, f"Could not fetch financial data for {symbol or company_name}. "
                                     "Company may not be listed or not found on Screener.in.")

        # Step 2: Compute ratios from screener data
        logger.info(f"[PublicMemo] Step 2: Computing ratios")
        ratios = calculate_ratios(screener_fin)

        # Enrich ratios with Screener's own computed ratios
        kr = screener_fin.get("key_ratios_from_screener", {})
        if kr.get("roce_pct"):     ratios.setdefault("roce", kr["roce_pct"])
        if kr.get("roe_pct"):      ratios.setdefault("roe", kr["roe_pct"])
        if kr.get("debtor_days"):  ratios.setdefault("debtor_days", kr["debtor_days"])
        if kr.get("inventory_days"): ratios.setdefault("inventory_days", kr["inventory_days"])
        if kr.get("interest_coverage"): ratios.setdefault("interest_coverage_ratio", kr["interest_coverage"])
        if kr.get("debt_equity_ratio"): ratios.setdefault("debt_equity_ratio", kr["debt_equity_ratio"])

        # Step 3: Web research (best-effort)
        logger.info(f"[PublicMemo] Step 3: Running web research")
        research_brief   = ""
        research_sources = []
        research_queries = []
        try:
            pl = screener_fin.get("profit_loss", {})
            bs = screener_fin.get("balance_sheet", {})
            research = run_research(company_name or symbol, industry, {
                "years":   pl.get("years", []),
                "revenue": pl.get("revenue", []),
                "pat":     pl.get("pat", []),
                "debt":    bs.get("borrowings", []),
            })
            research_brief    = research.get("brief", "")
            research_sources  = research.get("sources", [])
            research_queries  = research.get("queries_run", [])
            research_rounds   = research.get("round_summaries", [])
        except Exception as re_err:
            logger.warning(f"[PublicMemo] Research failed (non-fatal): {re_err}")

        # Step 4: Generate CAM memo
        logger.info(f"[PublicMemo] Step 4: Generating credit memo")
        cname = company_name or screener_fin.get("company_info", {}).get("name", symbol)
        # Data-quality gate first, so the LLM writes a confidence consistent with the cap
        dq = data_quality_report(screener_fin, ratios)
        memo_content = generate_cam_memo(
            screener_fin, ratios, cname,
            research_brief=research_brief,
            max_confidence=dq["max_confidence"],
        )
        # Clamp any residual + append the limitations section
        memo_content = apply_data_quality(memo_content, dq)
        memo_content = apply_figure_audit(memo_content, ratios)
        scorecard = compute_scorecard(screener_fin, ratios)
        sc_md = format_scorecard_md(scorecard)
        if sc_md:
            memo_content = sc_md + "\n\n" + memo_content

        # Embed research metadata into financials so it persists with the upload
        if research_brief:
            screener_fin["_research"] = {
                "brief":                       research_brief,
                "sources":                     research_sources,
                "queries_run":                 research_queries,
                "round_summaries":             research_rounds,
                "research_completeness_score": research.get("research_completeness_score", 0),
                "dimension_scores":            research.get("dimension_scores", {}),
            }

        # Step 5: Fetch live stock quote
        stock = fetch_stock_quote(symbol)

        return {
            "symbol":           symbol,
            "company_name":     cname,
            "is_listed":        True,
            "source":           "screener",
            "financials":       screener_fin,
            "ratios":           ratios,
            "memo_content":     memo_content,
            "stock":            stock,
            "research_used":    bool(research_brief),
            "research_brief":   research_brief,
            "research_sources": research_sources,
            "data_quality":     dq,
            "credit_rating":    scorecard,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[PublicMemo] Failed: {e}", exc_info=True)
        raise HTTPException(500, "Auto-analysis failed. Please try again.")


@app.post("/research")
async def research_company(data: ResearchRequest):
    """
    Autoresearch agent: run web research on a company and return a Research Brief.
    Also fetches Screener.in multi-year financials for the company (best-effort).
    Input: {company_name, sector/industry, financials_snapshot (optional)}
    Output: {brief, sources, queries_run, financials (if found on Screener)}
    """
    company_name = data.company_name
    industry     = data.industry or data.sector
    snapshot     = data.financials_snapshot

    if not company_name:
        raise HTTPException(400, "company_name is required")

    try:
        # Run web research (async-safe via thread)
        result = await asyncio.to_thread(run_research, company_name, industry, snapshot)

        # Also fetch Screener financials in parallel (best-effort)
        screener_fin: dict = {}
        try:
            if data.fetch_financials:
                screener_fin = await asyncio.to_thread(fetch_screener_financials, data.symbol, company_name)
        except Exception as se:
            logger.warning(f"[Research] Screener fetch failed: {se}")

        if screener_fin and screener_fin.get("profit_loss", {}).get("years"):
            result["financials"] = screener_fin

        return result
    except Exception as e:
        logger.error(f"Research failed: {e}", exc_info=True)
        raise HTTPException(500, "Research failed. Please try again.")


@app.post("/generate-memo")
async def generate_memo(data: GenerateMemoRequest):
    """
    Step 2 of pipeline: Given extracted financials + ratios, generate SBI CAM memo.
    Optionally accepts research_brief to enrich memo narrative with web intelligence.
    """
    financials     = data.financials
    ratios         = data.ratios
    company_name   = data.company_name
    covenants      = data.covenants
    research_brief = data.research_brief

    if not financials:
        raise HTTPException(400, "financials is required")

    try:
        dq = data_quality_report(financials, ratios)
        memo_content = generate_cam_memo(financials, ratios, company_name, covenants,
                                         research_brief, max_confidence=dq["max_confidence"])
        memo_content = apply_data_quality(memo_content, dq)
        memo_content = apply_figure_audit(memo_content, ratios)
        scorecard = compute_scorecard(financials, ratios)
        sc_md = format_scorecard_md(scorecard)
        if sc_md:
            memo_content = sc_md + "\n\n" + memo_content
        return {"memo_content": memo_content, "company_name": company_name,
                "data_quality": dq, "credit_rating": scorecard}
    except Exception as e:
        logger.error(f"Memo generation failed: {e}", exc_info=True)
        raise HTTPException(500, "Memo generation failed. Please try again.")


@app.post("/export-docx")
async def export_docx_endpoint(data: ExportDocxRequest):
    """Export memo text to .docx and return the file."""
    memo_content = data.memo_content
    company_name = data.company_name
    if not memo_content:
        raise HTTPException(400, "memo_content is required")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as tmp:
        tmp_path = tmp.name

    try:
        export_to_docx(memo_content, company_name, tmp_path)
        safe_name = company_name.replace(" ", "_").replace("/", "-")
        return FileResponse(
            tmp_path,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"CAM_{safe_name}.docx",
            background=BackgroundTask(os.unlink, tmp_path),  # sent, then removed
        )
    except Exception as e:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        logger.error(f"DOCX export failed: {e}", exc_info=True)
        raise HTTPException(500, "DOCX export failed. Please try again.")


@app.post("/export-pdf")
async def export_pdf_endpoint(data: ExportPdfRequest):
    """Export memo text to PDF and return the file."""
    # The built-in PDF fonts have no ₹ glyph (it printed as a black box), and
    # the Render image ships no TTF that does — "Rs" is the CAM convention.
    def _rs(t):
        return _re_mod.sub(r"₹\s*", "Rs ", t) if isinstance(t, str) else t
    memo_content = _rs(data.memo_content)
    company_name = data.company_name
    sections = {k: _rs(v) for k, v in (data.sections or {}).items()}   # optional: {key: content}
    if not memo_content and not sections:
        raise HTTPException(400, "memo_content or sections is required")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp_path = tmp.name

    try:
        import re as _re
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.lib import colors
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
            HRFlowable, KeepTogether,
        )
        from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from cam_v2 import is_number_column

        PAGE_W = A4[0] - 4 * cm   # usable width
        NAVY   = colors.HexColor('#13202F')   # the app's ink
        GOLD   = colors.HexColor('#0B5671')   # the app's teal accent
        LGREY  = colors.HexColor('#F5F5F5')
        MGREY  = colors.HexColor('#CCCCCC')

        doc = SimpleDocTemplate(
            tmp_path, pagesize=A4,
            leftMargin=2*cm, rightMargin=2*cm, topMargin=2.2*cm, bottomMargin=2*cm,
            title=f"CAM — {company_name}", author="CreditGuard AI",
        )
        base_styles = getSampleStyleSheet()

        s_cover_title = ParagraphStyle('CoverTitle', fontSize=22, leading=28,
            textColor=NAVY, fontName='Helvetica-Bold', spaceAfter=6, alignment=TA_LEFT)
        s_cover_sub = ParagraphStyle('CoverSub', fontSize=11, leading=16,
            textColor=colors.HexColor('#555555'), spaceAfter=4, alignment=TA_LEFT)
        s_h1 = ParagraphStyle('H1', fontSize=14, leading=18, fontName='Helvetica-Bold',
            textColor=NAVY, spaceBefore=18, spaceAfter=4, borderPad=0, keepWithNext=1)
        s_h2 = ParagraphStyle('H2', fontSize=11, leading=15, fontName='Helvetica-Bold',
            textColor=NAVY, spaceBefore=10, spaceAfter=4, keepWithNext=1)
        s_body = ParagraphStyle('Body', fontSize=9.5, leading=15,
            textColor=colors.black, spaceAfter=6, alignment=TA_LEFT)
        s_bullet = ParagraphStyle('Bullet', fontSize=9.5, leading=14,
            leftIndent=12, bulletIndent=0, spaceAfter=3)
        s_tbl_hdr = ParagraphStyle('TblHdr', fontSize=8.5, leading=12,
            fontName='Helvetica-Bold', textColor=colors.white, alignment=TA_CENTER)
        s_tbl_cell = ParagraphStyle('TblCell', fontSize=8, leading=11,
            textColor=colors.black, alignment=TA_LEFT)
        s_tbl_cell_r = ParagraphStyle('TblCellR', fontSize=8, leading=11,
            textColor=colors.black, alignment=TA_RIGHT)
        s_tbl_hdr_sm = ParagraphStyle('TblHdrSm', parent=s_tbl_hdr, fontSize=6.6, leading=8.5)
        s_tbl_cell_sm = ParagraphStyle('TblCellSm', parent=s_tbl_cell, fontSize=6.6, leading=8.5)
        s_tbl_cell_r_sm = ParagraphStyle('TblCellRSm', parent=s_tbl_cell_r, fontSize=6.6, leading=8.5)
        s_footer = ParagraphStyle('Footer', fontSize=7.5, textColor=colors.grey,
            spaceBefore=16, alignment=TA_CENTER)
        s_disclaimer = ParagraphStyle('Disc', fontSize=7, textColor=colors.HexColor('#888888'),
            spaceBefore=4, alignment=TA_CENTER)

        def safe_xml(text: str) -> str:
            """Escape XML chars, then restore approved ReportLab tags."""
            text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            # Restore bold: **word** → <b>word</b>
            text = _re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
            # Restore italic: *word* or _word_ (not snake_case inside words)
            text = _re.sub(r'\*(.+?)\*', r'<i>\1</i>', text)
            text = _re.sub(r'(?<![\w])_(.+?)_(?![\w])', r'<i>\1</i>', text)
            return text

        def parse_md_table(lines: list[str]):
            """Parse markdown table lines into list-of-lists. Returns None if not a table."""
            rows = []
            for line in lines:
                line = line.strip()
                if not line.startswith('|'):
                    break
                if _re.match(r'^\|[-| :]+\|$', line):   # separator row
                    continue
                cells = [c.strip() for c in line.strip('|').split('|')]
                rows.append(cells)
            return rows if len(rows) >= 2 else None

        def build_rl_table(rows: list[list[str]]) -> Table:
            """Build a styled ReportLab Table from a list-of-lists."""
            n_cols = max(len(r) for r in rows)
            # Widths from content: each column gets a share proportional to its
            # longest cell (capped), so a 10-year spread keeps its numbers on one
            # line instead of a 38%-wide label column squeezing them ("1,98 / 3").
            plain = [[_re.sub(r"[*_`]", "", str(c)) for c in (r + [""] * (n_cols - len(r)))] for r in rows]
            longest = [max(len(r[j]) for r in plain) for j in range(n_cols)]
            head_word = [max((len(w) for w in plain[0][j].split()), default=0) for j in range(n_cols)]
            weights = [max(min(l + 1, 46 if j == 0 else 34), head_word[j] + 2, 6) for j, l in enumerate(longest)]
            total = sum(weights) or 1
            col_w = [PAGE_W * w / total for w in weights]
            # Hard floor: the longest single word in a column must fit on one line
            # ("FY27E" wrapped to "FY27 / E"); take the space from wider columns.
            def word_floor(small: bool) -> list[float]:
                hdr, cell, pad = (s_tbl_hdr_sm, s_tbl_cell_sm, 6) if small else (s_tbl_hdr, s_tbl_cell, 10)
                return [min(PAGE_W * 0.45, pad + 1 + max(
                    (stringWidth(w, 'Helvetica-Bold', hdr.fontSize if k == 0 else cell.fontSize)
                     for k, r in enumerate(plain) for w in r[j].split()), default=0)) for j in range(n_cols)]
            # Smaller type when there are many columns or the words would not fit.
            wide = n_cols >= 8 or sum(word_floor(False)) >= PAGE_W
            floor = word_floor(wide)
            if sum(floor) < PAGE_W:
                for _ in range(3):
                    short = [j for j in range(n_cols) if col_w[j] < floor[j]]
                    if not short:
                        break
                    need = sum(floor[j] - col_w[j] for j in short)
                    for j in short:
                        col_w[j] = floor[j]
                    spare = [j for j in range(n_cols) if j not in short and col_w[j] > floor[j]]
                    room = sum(col_w[j] - floor[j] for j in spare) or 1
                    for j in spare:
                        col_w[j] -= need * (col_w[j] - floor[j]) / room
            # Right-align only numeric columns; text columns (Mitigant, Remarks,
            # Facility Type) were right-aligned too and read badly.
            body = [r + [''] * (n_cols - len(r)) for r in rows[1:]]
            numeric_col = [j > 0 and is_number_column([r[j] for r in body]) for j in range(n_cols)]
            pdf_rows = []
            for i, row in enumerate(rows):
                # Pad short rows
                row = row + [''] * (n_cols - len(row))
                if i == 0:
                    pdf_rows.append([Paragraph(safe_xml(c), s_tbl_hdr_sm if wide else s_tbl_hdr) for c in row])
                else:
                    cells = []
                    for j, c in enumerate(row):
                        if wide:
                            style = s_tbl_cell_r_sm if numeric_col[j] else s_tbl_cell_sm
                        else:
                            style = s_tbl_cell_r if numeric_col[j] else s_tbl_cell
                        cells.append(Paragraph(safe_xml(c), style))
                    pdf_rows.append(cells)

            tbl = Table(pdf_rows, colWidths=col_w, repeatRows=1)
            tbl_style = TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), NAVY),
                ('TEXTCOLOR',  (0, 0), (-1, 0), colors.white),
                ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE',   (0, 0), (-1, 0), 8.5),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, LGREY]),
                ('GRID',       (0, 0), (-1, -1), 0.4, MGREY),
                ('VALIGN',     (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING',  (0, 0), (-1, -1), 3 if wide else 5),
                ('RIGHTPADDING', (0, 0), (-1, -1), 3 if wide else 5),
                ('TOPPADDING',   (0, 0), (-1, -1), 2.5 if wide else 4),
                ('BOTTOMPADDING',(0, 0), (-1, -1), 2.5 if wide else 4),
            ])
            tbl.setStyle(tbl_style)
            return tbl

        SECTION_TITLES = {
            "executive_summary":     "1. Executive Summary",
            "group_organogram":      "2. Group Structure / Organogram",
            "promoter_background":   "3. Promoter & Management Profile",
            "business_profile":      "4. Business Profile",
            "industry_analysis":     "5. Industry Analysis",
            "financial_analysis":    "6. Financial Analysis & CMA",
            "working_capital_analysis": "7. Working Capital Assessment",
            "banking_arrangement":   "8. Banking Arrangement",
            "proposed_structure":    "9. Proposed Credit Structure",
            "peer_comparison":       "10. Peer Comparison",
            "risk_summary":          "11. Key Issues & Risk Assessment",
            "recommendation":        "12. Recommendation & Covenants",
        }

        def render_markdown_block(text: str, story: list):
            """Convert a markdown content block into ReportLab flowables."""
            lines = text.split('\n')
            i = 0
            while i < len(lines):
                line = lines[i]
                stripped = line.strip()

                # Blank line
                if not stripped:
                    story.append(Spacer(1, 0.15*cm))
                    i += 1
                    continue

                # Heading #, ## or ###
                if stripped.startswith('# '):
                    story.append(Paragraph(safe_xml(stripped[2:]), s_h1))
                    i += 1
                    continue
                if stripped.startswith('### '):
                    story.append(Paragraph(safe_xml(stripped[4:]), s_h2))
                    i += 1
                    continue
                if stripped.startswith('## '):
                    story.append(Paragraph(safe_xml(stripped[3:]), s_h1))
                    story.append(HRFlowable(width='100%', thickness=1, color=GOLD, spaceAfter=6))
                    i += 1
                    continue

                # Group organogram diagram (```organogram JSON``` from cam_v2)
                if stripped.startswith("```organogram"):
                    block = []
                    i += 1
                    while i < len(lines) and not lines[i].strip().startswith("```"):
                        block.append(lines[i])
                        i += 1
                    i += 1
                    try:
                        import organogram as _og
                        story.append(Spacer(1, 0.2*cm))
                        story.append(_og.to_reportlab(json.loads("\n".join(block)), PAGE_W))
                        story.append(Spacer(1, 0.3*cm))
                    except Exception as _e:
                        logger.warning(f"[export-pdf] organogram render failed: {_e}")
                    continue
                if stripped.startswith("```"):  # other fenced blocks: skip the fence lines
                    i += 1
                    continue

                # Markdown table: collect all consecutive table lines
                if stripped.startswith('|'):
                    tbl_lines = []
                    while i < len(lines) and lines[i].strip().startswith('|'):
                        tbl_lines.append(lines[i])
                        i += 1
                    rows = parse_md_table(tbl_lines)
                    if rows:
                        story.append(Spacer(1, 0.2*cm))
                        story.append(build_rl_table(rows))
                        story.append(Spacer(1, 0.2*cm))
                    continue

                # Bullet point
                if stripped.startswith('- ') or stripped.startswith('* '):
                    story.append(Paragraph('• ' + safe_xml(stripped[2:]), s_bullet))
                    i += 1
                    continue

                # Numbered list
                if _re.match(r'^\d+[\.\)]\s', stripped):
                    story.append(Paragraph(safe_xml(stripped), s_bullet))
                    i += 1
                    continue

                # Horizontal rule
                if stripped in ('---', '***', '___'):
                    story.append(HRFlowable(width='100%', thickness=0.5, color=MGREY))
                    i += 1
                    continue

                # Normal paragraph
                story.append(Paragraph(safe_xml(stripped), s_body))
                i += 1

        # ── Cover page ────────────────────────────────────────────────────────
        story = []
        status = sections.get("_meta_status") or "AI draft — pending RM review"
        story.append(Spacer(1, 1.5*cm))
        story.append(HRFlowable(width='100%', thickness=3, color=GOLD))
        story.append(Spacer(1, 0.4*cm))
        story.append(Paragraph("CREDIT APPRAISAL MEMORANDUM", s_cover_title))
        story.append(Paragraph(company_name, ParagraphStyle('CoName', fontSize=16,
            fontName='Helvetica-Bold', textColor=GOLD, spaceAfter=10)))
        story.append(Spacer(1, 0.3*cm))

        import datetime
        today = datetime.date.today().strftime("%d %B %Y")
        story.append(Paragraph(f"Date: {today}  |  Prepared by: CreditGuard AI (RM Review Required)", s_cover_sub))
        story.append(Paragraph(f"Status: {status} — Confidential", s_cover_sub))
        story.append(Spacer(1, 0.4*cm))
        story.append(HRFlowable(width='100%', thickness=1, color=NAVY))
        story.append(Spacer(1, 2*cm))

        # Cover summary table
        cover_rows = [
            ["Borrower", company_name],
            ["Sector", sections.get("_meta_sector", "—")],
            ["Facility", sections.get("_meta_facility", "—")],
            ["Date", today],
            ["RM", sections.get("_meta_rm", "—")],
            ["Status", status],
            *([["Source accounts", sections["_meta_entity"]]] if sections.get("_meta_entity") else []),
        ]
        cover_tbl = Table(cover_rows, colWidths=[PAGE_W*0.3, PAGE_W*0.7])
        cover_tbl.setStyle(TableStyle([
            ('FONTNAME',  (0,0), (0,-1), 'Helvetica-Bold'),
            ('FONTSIZE',  (0,0), (-1,-1), 9.5),
            ('LEADING',   (0,0), (-1,-1), 14),
            ('TEXTCOLOR', (0,0), (0,-1), NAVY),
            ('ROWBACKGROUNDS', (0,0), (-1,-1), [colors.white, LGREY]),
            ('GRID', (0,0), (-1,-1), 0.3, MGREY),
            ('LEFTPADDING',  (0,0), (-1,-1), 6),
            ('RIGHTPADDING', (0,0), (-1,-1), 6),
            ('TOPPADDING',   (0,0), (-1,-1), 5),
            ('BOTTOMPADDING',(0,0), (-1,-1), 5),
        ]))
        story.append(cover_tbl)
        story.append(Spacer(1, 1*cm))
        story.append(Paragraph(
            "This memorandum has been AI-assisted and must be reviewed, verified, and approved by the "
            "Relationship Manager and Credit Officer before submission to the Sanctioning Authority. "
            "All figures must be verified against audited financial statements.",
            s_disclaimer))

        from reportlab.platypus import PageBreak
        story.append(PageBreak())

        # ── Section content ───────────────────────────────────────────────────
        # `_meta_*` keys only feed the cover table; they must not switch the body
        # to section mode (that renders an empty memo).
        body_sections = {k: v for k, v in sections.items() if not k.startswith("_meta_")}
        if body_sections:
            for sec_key, sec_title in SECTION_TITLES.items():
                content = body_sections.get(sec_key, '')
                if not content or not content.strip():
                    continue
                story.append(Paragraph(sec_title, s_h1))
                story.append(HRFlowable(width='100%', thickness=1.5, color=GOLD, spaceAfter=6))
                render_markdown_block(content, story)
                story.append(Spacer(1, 0.3*cm))
        else:
            render_markdown_block(memo_content, story)

        # ── Footer ────────────────────────────────────────────────────────────
        story.append(Spacer(1, 1*cm))
        story.append(HRFlowable(width='100%', thickness=0.5, color=MGREY))
        story.append(Paragraph(
            "CreditGuard AI — AI-Assisted Credit Appraisal Draft — CONFIDENTIAL — "
            "Must be reviewed and approved by authorised credit officer before submission.",
            s_footer))

        from reportlab.pdfgen import canvas as _canvas

        class NumberedCanvas(_canvas.Canvas):
            """Two passes, so each page can carry 'Page n of N'."""
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._saved = []

            def showPage(self):
                self._saved.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                for n, state in enumerate(self._saved, 1):
                    self.__dict__.update(state)
                    if n > 1:
                        self.setFont("Helvetica", 7.5)
                        self.setFillColor(colors.HexColor("#5B6773"))
                        self.drawString(2*cm, A4[1] - 1.3*cm, f"Credit Appraisal Memorandum — {company_name}"[:95])
                        self.drawRightString(A4[0] - 2*cm, A4[1] - 1.3*cm, "Confidential")
                        self.setStrokeColor(MGREY)
                        self.setLineWidth(0.5)
                        self.line(2*cm, A4[1] - 1.5*cm, A4[0] - 2*cm, A4[1] - 1.5*cm)
                        self.drawString(2*cm, 1.1*cm, status)
                        self.drawRightString(A4[0] - 2*cm, 1.1*cm, f"Page {n} of {len(self._saved)}")
                    super().showPage()
                super().save()

        doc.build(story, canvasmaker=NumberedCanvas)

        safe_name = company_name.replace(" ", "_").replace("/", "-")
        return FileResponse(
            tmp_path,
            media_type="application/pdf",
            filename=f"CAM_{safe_name}.pdf",
            background=BackgroundTask(os.unlink, tmp_path),  # sent, then removed
        )
    except Exception as e:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        logger.error(f"PDF export failed: {e}", exc_info=True)
        raise HTTPException(500, "PDF export failed. Please try again.")


@app.post("/annual-report/analyse")
def analyse_annual_report_endpoint(data: AnalyseAnnualReportRequest):
    """Download a filed annual report (BSE PDF) and extract credit facts per topic,
    plus the group structure for the organogram. Sync on purpose (threadpool)."""
    import annual_report as ar_mod
    if not data.url.startswith(("https://www.bseindia.com/", "https://www.nseindia.com/", "https://nsearchives.nseindia.com/")):
        raise HTTPException(400, "Only BSE / NSE filing URLs are accepted")
    try:
        result = ar_mod.analyse(data.url, data.company_name, _llm)
    except Exception as e:
        logger.error(f"[AR] analysis failed for {data.url}: {e}", exc_info=True)
        raise HTTPException(502, "Could not download or read the annual report.")
    board = ((result.get("topics") or {}).get("board") or {}).get("directors") or []
    promoters = [d.get("name") for d in board if "promoter" in str(d.get("category") or "").lower() and d.get("name")]
    group = ar_mod.group_structure_from(
        result, data.company_name, data.promoter_holding_pct,
        ("Promoter group (" + ", ".join(promoters) + ")") if promoters else None)
    return {"annual_report": result, "group_structure": group}


@app.post("/cam/draft-sections")
def draft_cam_sections_endpoint(data: DraftSectionsRequest):
    """
    Generate AI-drafted CAM note sections for a borrower.
    Input: {financials, ratios, company_name, research_brief (opt), regenerate (opt section key)}
    Output: {sections: {section_key: {content, user_edited, ai_generated, ...}}}

    Sync `def` on purpose: generation blocks for minutes, so FastAPI must run
    it in its threadpool — an `async def` here freezes the event loop (and
    /health) for the whole generation.
    """
    financials     = data.financials
    ratios         = data.ratios
    company_name   = data.company_name
    research_brief = data.research_brief
    regenerate     = data.regenerate   # section key, list of keys, or None

    if not financials:
        raise HTTPException(400, "financials is required")

    # `peers` was accepted here but never reached the drafting code. The prompt
    # builders read everything from `financials`, so merge both in.
    financials = {**financials}
    if data.peers:
        financials["peers"] = data.peers
    if data.facility:
        financials["facility"] = data.facility

    # Detailed CAM when the deep Screener spread is available (listed borrowers).
    if (financials.get("deep") or {}).get("years"):
        import cam_v2
        try:
            logger.info(f"[CAMv2] Drafting detailed CAM for {company_name}, regenerate={regenerate!r}")
            ensure_listed_name(financials)
            sections = cam_v2.generate(
                financials, company_name, research_brief, data.rm_inputs, data.annual_report,
                data.group_structure, llm=_llm, sector=data.sector, only=regenerate,
            )
        except Exception as e:
            logger.error(f"CAM v2 generation failed: {e}", exc_info=True)
            raise HTTPException(500, "CAM section generation failed. Please try again.")
        drafted = sum(1 for k, v in sections.items() if isinstance(v, dict) and v.get("ai_generated") and v.get("drafted"))
        if drafted == 0 and not regenerate:
            raise HTTPException(502, "AI drafting failed: the provider returned no content. Please try again.")
        return {"sections": sections, "company_name": company_name, "sections_drafted": drafted, "version": 2}

    # Callers (e.g. the api-server) may not pre-compute ratios; do it here so the
    # ratio-covenant table and ratio-aware narrative are populated.
    if not ratios:
        ratios = calculate_ratios(financials)

    try:
        logger.info(f"[CAM] Drafting sections for {company_name}, regenerate={regenerate!r}")
        # The legacy generator redrafts one key at a time; a multi-key retry redrafts everything.
        legacy_key = regenerate if isinstance(regenerate, str) else (regenerate[0] if regenerate and len(regenerate) == 1 else None)
        sections = generate_cam_sections(financials, ratios, company_name, research_brief, legacy_key)
    except Exception as e:
        logger.error(f"CAM section generation failed: {e}", exc_info=True)
        raise HTTPException(500, "CAM section generation failed. Please try again.")

    # Honesty gate: a 200 with no drafted content reads as success in the UI.
    drafted = sum(
        1 for s in sections.values()
        if isinstance(s, dict) and (s.get("content") or "").strip()
    )
    if drafted == 0:
        provider = os.getenv("MEMO_PROVIDER", "openrouter")
        logger.error(f"[CAM] All sections came back empty — provider '{provider}' produced no content")
        raise HTTPException(
            502,
            f"AI drafting failed: the '{provider}' provider returned no content for any section. "
            "Check the provider configuration (API key, model, service availability) and try again.",
        )

    return {"sections": sections, "company_name": company_name, "sections_drafted": drafted}


@app.post("/evaluate-covenants")
async def evaluate_covenants_endpoint(data: EvaluateCovenantsRequest):
    """
    Evaluate covenant conditions against current ratios.
    Input: {ratios: {...}, covenants: [{ratio_name, operator, threshold}]}
    """
    ratios    = data.ratios
    covenants = data.covenants
    if not ratios:
        raise HTTPException(400, "ratios is required")

    results = evaluate_covenants(ratios, covenants)
    breach_count = sum(1 for r in results if r.get("is_breached"))
    return {"results": results, "breach_count": breach_count, "total": len(results)}


@app.post("/risk-flags")
async def get_risk_flags(data: RiskFlagsRequest):
    """
    Generate risk flags from financial ratios.
    Input: {ratios: {...}, financials: {...}}
    Output: {flags: [...], high_count, medium_count, low_count}
    """
    ratios     = data.ratios
    financials = data.financials
    if not ratios:
        raise HTTPException(400, "ratios is required")
    flags = generate_risk_flags(ratios, financials)
    return {
        "flags":        flags,
        "high_count":   sum(1 for f in flags if f["severity"] == "high"),
        "medium_count": sum(1 for f in flags if f["severity"] == "medium"),
        "low_count":    sum(1 for f in flags if f["severity"] == "low"),
    }


@app.post("/analyze")
async def analyze_full(
    file: UploadFile = File(...),
    company_name: str = Form(default=""),
    generate_memo_flag: str = Form(default="true"),
):
    """
    Full pipeline in one call: extract → compute ratios → generate CAM memo.
    Returns financials, ratios, and memo_content.
    """
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported")

    content = await file.read()
    if len(content) < 1000:
        raise HTTPException(400, "File too small")
    _check_upload_size(content)

    logger.info(f"Full analysis: {file.filename} ({len(content)/1024/1024:.1f} MB)")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        financials = extract_financials_multi_pass(tmp_path, company_name)
        ratios = calculate_ratios(financials)
        cname = company_name or financials.get("company_info", {}).get("name", "Unknown Borrower")

        memo_content = ""
        if generate_memo_flag.lower() == "true":
            memo_content = generate_cam_memo(financials, ratios, cname)

        return {
            "financials": financials,
            "ratios": ratios,
            "memo_content": memo_content,
            "company_name": cname,
        }
    except Exception as e:
        logger.error(f"Full analysis failed: {e}", exc_info=True)
        raise HTTPException(500, "Analysis failed. Please try again.")
    finally:
        os.unlink(tmp_path)


# ── Bank Statement Analysis ───────────────────────────────────────────────────
@app.post("/analyze-bank-statement")
async def analyze_bank_statement_endpoint(
    file: UploadFile = File(...),
    period_from: str = Form(""),
    period_to: str = Form(""),
    account_holder: str = Form(""),
):
    """
    Banker-grade bank statement analysis.
    Accepts CSV / Excel / text-based PDF; returns structured analysis with risk flags + score.
    """
    if not file.filename:
        raise HTTPException(400, "No file uploaded")
    content = await file.read()
    if len(content) < 200:
        raise HTTPException(400, "File too small to be a valid bank statement")
    _check_upload_size(content)

    name = file.filename.lower()
    if not (name.endswith(".csv") or name.endswith(".xlsx") or name.endswith(".xls") or name.endswith(".pdf")):
        raise HTTPException(400, "Unsupported file type. Upload CSV, Excel, or PDF.")

    try:
        result = await asyncio.to_thread(
            analyze_bank_statement,
            content,
            file.filename,
            period_from or None,
            period_to or None,
            account_holder or None,
        )
        return result
    except ValueError as ve:
        logger.error(f"Bank statement parse error: {ve}")
        raise HTTPException(400, str(ve))
    except Exception as e:
        logger.error(f"Bank statement analysis failed: {e}", exc_info=True)
        raise HTTPException(500, "Analysis failed. Please try again.")


# ── GST Returns Analysis ──────────────────────────────────────────────────────
# Uploaded files are analysed in memory and never written to disk or the database.
@app.post("/analyze-gst")
async def analyze_gst_endpoint(
    file: UploadFile = File(...),
    bank_file: Optional[UploadFile] = File(None),
    legal_name: str = Form(""),
    gstin: str = Form(""),
    financials_turnover: str = Form(""),
):
    """Monthly GST summary (Excel/CSV) -> turnover, tax, filing, concentration, reconciliation."""
    if not file.filename:
        raise HTTPException(400, "No file uploaded")
    content = await file.read()
    _check_upload_size(content)
    name = file.filename.lower()
    if not (name.endswith(".xlsx") or name.endswith(".xls") or name.endswith(".csv")):
        raise HTTPException(400, "Upload the GST summary as Excel (.xlsx) or CSV.")

    fin: Optional[float] = None
    if financials_turnover.strip():
        try:
            fin = float(financials_turnover.replace(",", ""))
        except ValueError:
            raise HTTPException(400, "Turnover per financials must be a number in rupees.")
        if fin <= 0:
            fin = None

    bank_analysis = None
    if bank_file is not None and bank_file.filename:
        bank_bytes = await bank_file.read()
        _check_upload_size(bank_bytes)
        bname = bank_file.filename.lower()
        if not bname.endswith((".csv", ".xlsx", ".xls", ".pdf")):
            raise HTTPException(400, "Bank statement must be CSV, Excel or PDF.")
        try:
            bank_analysis = await asyncio.to_thread(analyze_bank_statement, bank_bytes, bank_file.filename, None, None, None)
        except ValueError as ve:
            raise HTTPException(400, f"Bank statement: {ve}")

    try:
        return await asyncio.to_thread(
            analyze_gst_returns, content, file.filename, legal_name or None, gstin or None, fin, bank_analysis,
        )
    except ValueError as ve:
        raise HTTPException(400, str(ve))
    except Exception as e:
        logger.error(f"GST analysis failed: {e}", exc_info=True)
        raise HTTPException(500, "Analysis failed. Please try again.")


@app.get("/gst-template")
async def gst_template_endpoint():
    from fastapi.responses import Response
    data = await asyncio.to_thread(build_gst_template)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="CreditGuard_GST_summary_template.xlsx"'},
    )


# ── Bank Statement Excel Export ───────────────────────────────────────────────
@app.post("/analyze-bank-statement/excel")
async def export_bank_statement_excel(
    file: UploadFile = File(...),
    period_from: str = Form(""),
    period_to: str = Form(""),
    account_holder: str = Form(""),
):
    """
    Run bank-statement analysis and return a multi-sheet Excel workbook with:
    Summary, Risk Flags, Underwriter Notes, Monthly Trend, Transactions (full ledger),
    Recurring Credits, Recurring Debits, EMI Obligations, Cash Activity,
    Cheque Returns, Counterparty Concentration.
    """
    if not file.filename:
        raise HTTPException(400, "No file uploaded")
    content = await file.read()
    if len(content) < 200:
        raise HTTPException(400, "File too small to be a valid bank statement")
    _check_upload_size(content)

    name = file.filename.lower()
    if not (name.endswith(".csv") or name.endswith(".xlsx") or name.endswith(".xls") or name.endswith(".pdf")):
        raise HTTPException(400, "Unsupported file type. Upload CSV, Excel, or PDF.")

    try:
        analysis = await asyncio.to_thread(
            analyze_bank_statement,
            content,
            file.filename,
            period_from or None,
            period_to or None,
            account_holder or None,
        )
        xlsx_bytes = await asyncio.to_thread(export_to_excel, analysis)
    except ValueError as ve:
        raise HTTPException(400, str(ve))
    except Exception as e:
        logger.error(f"Bank statement Excel export failed: {e}", exc_info=True)
        raise HTTPException(500, "Export failed. Please try again.")

    from fastapi.responses import Response
    safe_holder = (account_holder or "statement").replace("/", "_").replace("\\", "_").strip() or "statement"
    filename_out = f"BankStatementAnalysis_{safe_holder}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename_out}"'},
    )
