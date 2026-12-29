"""
Autoresearch agent — genuine Karpathy-style iterative loop.

Pattern (from Karpathy's "Deep Research" concept):
  1. Bootstrap: broad initial queries about the company
  2. LLM reflects on what it found, identifies knowledge gaps,
     and GENERATES the next targeted search queries
  3. Execute those queries, add findings to context
  4. Repeat for MAX_ROUNDS
  5. Final synthesis into structured Research Brief

The LLM drives the search — not pre-defined templates.
"""
import os
import re
import socket
import ipaddress
import time
import logging
import httpx
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import urlparse
from typing import Dict, Any, List, Optional, Tuple

from guardrails import sanitize_web_content, wrap_untrusted, UNTRUSTED_CONTENT_NOTICE

logger = logging.getLogger(__name__)

MAX_ROUNDS          = 1      # follow-up rounds after the seed searches; a second cost ~20 s and AI quota the draft needs
ROUND_DEADLINE_SECONDS = 45  # no new round after this; the RM is waiting
WEB_CONTEXT_CHARS   = 30000  # was 5,000-8,000, which the background text alone filled
WIKI_CONTEXT_CHARS  = 4000
RESULTS_PER_QUERY   = 3      # DDG results per query
QUERIES_PER_ROUND   = 3      # queries the LLM generates per round
FULL_PAGES_PER_ROUND= 2      # pages to fetch per round
PAGE_MAX_CHARS      = 2500
SCORE_EARLY_STOP    = 85     # stop if avg completeness >= this %
SKIP_DOMAINS        = {"twitter.com", "x.com", "facebook.com", "instagram.com",
                       "youtube.com", "linkedin.com", "reddit.com"}


# ── Low-level web helpers ──────────────────────────────────────────────────────

def _ddg_search(query: str, max_results: int = RESULTS_PER_QUERY) -> List[dict]:
    try:
        from ddgs import DDGS
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
        return [
            {"title": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", "")}
            for r in results
        ]
    except Exception as e:
        logger.warning(f"DDG search failed for '{query}': {e}")
        return []


def _is_safe_public_url(url: str) -> bool:
    """SSRF guard: only http(s) to a public IP. Blocks loopback/private/link-local
    /reserved ranges and unresolvable hosts. URLs here derive from web-search
    results seeded by user input, so they must not be trusted to be external."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def _fetch_page(url: str, max_chars: int = PAGE_MAX_CHARS) -> str:
    if any(d in url for d in SKIP_DOMAINS) or url.endswith(".pdf"):
        return ""
    if not _is_safe_public_url(url):
        logger.warning(f"Blocked non-public/unsafe URL: {url[:120]}")
        return ""
    try:
        # allow_redirects off-by-default would be ideal, but some sources 301 to
        # canonical hosts; we re-validate the final URL after the request.
        resp = httpx.get(url, timeout=8.0, follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (compatible; CreditResearchBot/1.0)"})
        # A redirect could have landed on an internal address — re-check.
        if not _is_safe_public_url(str(resp.url)):
            logger.warning(f"Blocked redirect to unsafe URL: {str(resp.url)[:120]}")
            return ""
        resp.raise_for_status()
        text = re.sub(r"<style[^>]*>.*?</style>", " ", resp.text, flags=re.DOTALL)
        text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.DOTALL)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = text[:max_chars]
        return sanitize_web_content(text)
    except Exception:
        return ""


# ── LLM call (Ollama, with optional Gemini fallback) ──────────────────────────

def _llm_call(prompt: str) -> Optional[str]:
    """
    Call the configured LLM.
    Controlled by RESEARCHER_PROVIDER env var ("groq" | "gemini" | "ollama"), default "groq".
    """
    provider = os.getenv("RESEARCHER_PROVIDER", "openrouter").lower()

    if provider == "openrouter":
        result = _openrouter_call(prompt)
        if result:
            return result
        logger.warning("[Research] OpenRouter failed, trying Groq fallback")
        return _groq_call(prompt)

    if provider == "groq":
        result = _groq_call(prompt)
        if result:
            return result
        logger.warning("[Research] Groq failed, trying Gemini fallback")
        return _gemini_call(prompt)

    if provider == "gemini":
        result = _gemini_call(prompt)
        if result:
            return result
        logger.warning("[Research] Gemini failed, trying free fallback providers")
        from llm_providers import fallback
        return fallback(prompt) or None

    result = _ollama_call(prompt)
    if result:
        return result
    logger.warning("[Research] Ollama call failed, trying Groq fallback")
    return _groq_call(prompt)


def _openrouter_call(prompt: str) -> Optional[str]:
    try:
        from openai import OpenAI
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            return None
        client = OpenAI(api_key=api_key, base_url="https://openrouter.ai/api/v1")
        system = (
            "You are a senior credit analyst conducting web research for "
            "a Credit Appraisal Memorandum at an Indian bank. "
            "Be concise, factual, and cite specific details from the research provided."
        )
        chat = client.chat.completions.create(
            model=os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-chat:free"),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=2048,
        )
        return chat.choices[0].message.content.strip()
    except Exception as e:
        logger.error(f"[Research] OpenRouter call failed: {e}")
        return None


def _groq_call(prompt: str) -> Optional[str]:
    try:
        from groq import Groq
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            return None
        client = Groq(api_key=api_key)
        system = (
            "You are a senior credit analyst conducting web research for "
            "a Credit Appraisal Memorandum at an Indian bank. "
            "Be concise, factual, and cite specific details from the research provided."
        )
        chat = client.chat.completions.create(
            model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=2048,
        )
        return chat.choices[0].message.content.strip()
    except Exception as e:
        logger.error(f"[Research] Groq call failed: {e}")
        return None


def _ollama_call(prompt: str) -> Optional[str]:
    ollama_url   = os.getenv("OLLAMA_URL",   "http://localhost:11434")
    ollama_model = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
    try:
        resp = httpx.post(
            f"{ollama_url}/v1/chat/completions",
            json={
                "model": ollama_model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a senior credit analyst conducting web research for "
                            "a Credit Appraisal Memorandum at an Indian bank. "
                            "Be concise, factual, and cite specific details from the research provided."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                "stream": False,
            },
            timeout=120.0,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        logger.error(f"[Research] Ollama call failed: {e}")
        return None


def _gemini_call(prompt: str) -> Optional[str]:
    try:
        from llm_providers import gemini_text
        return gemini_text(prompt, timeout_ms=45_000, label="Research") or None  # SDK default: no timeout
    except Exception as e:
        logger.error(f"[Research] Gemini call failed: {e}")
        return None


def _fin_summary(snap: dict) -> str:
    years   = snap.get("years", [])
    revenue = snap.get("revenue", [])
    pat     = snap.get("pat", [])
    debt    = snap.get("debt", [])
    lines   = []
    for i, yr in enumerate(years):
        parts = []
        if i < len(revenue) and revenue[i] is not None: parts.append(f"Revenue ₹{float(revenue[i]):,.0f} Cr")
        if i < len(pat)     and pat[i] is not None:     parts.append(f"PAT ₹{float(pat[i]):,.0f} Cr")
        if i < len(debt)    and debt[i] is not None:    parts.append(f"Debt ₹{float(debt[i]):,.0f} Cr")
        if parts:
            lines.append(f"  {yr}: {', '.join(parts)}")
    return "\n".join(lines) if lines else "Not provided"


# ── Reflection step: LLM identifies gaps and generates next queries ────────────

def _reflect(
    context_so_far: str,
    company_name: str,
    industry: str,
    fin_summary: str,
    round_num: int,
) -> Tuple[str, List[str], Dict[str, int]]:
    """
    Karpathy-style evaluate step: LLM reflects on findings,
    identifies gaps, generates targeted queries, AND self-scores
    its research completeness on 7 credit-relevant dimensions.

    Returns (summary_text, [query1, query2, query3], {dimension: score})
    """
    prompt = f"""You are a senior credit analyst conducting web research for a Credit Risk Summary.

SUBJECT: {company_name} | Industry: {industry} (India)
KNOWN FINANCIALS:
{fin_summary}

{UNTRUSTED_CONTENT_NOTICE}

RESEARCH GATHERED SO FAR (Round {round_num}):
{context_so_far}

---
Your job now:

Today is {date.today():%d %B %Y}. Do not put search phrases in quotation marks.

STEP 1 — Briefly summarise what you have learned (2-3 lines max).

STEP 2 — List the 3 most critical gaps for a credit risk assessment that are still unanswered. Be specific (e.g. "promoter shareholding pledge %" or "whether ICRA rating was downgraded in the last year" or "main raw material cost exposure").

STEP 3 — Generate exactly 3 targeted web search queries to fill those gaps. Each query must be specific and different from queries already run. Write India-focused queries.

STEP 4 — Rate your research completeness (0-100%) on each dimension:

Output ONLY in this format (no extra text):

SUMMARY: <2-3 sentences>

GAPS:
1. <gap>
2. <gap>
3. <gap>

QUERIES:
1. <search query>
2. <search query>
3. <search query>

SCORES:
company_profile: <0-100>
management: <0-100>
financials: <0-100>
industry: <0-100>
competition: <0-100>
credit_signals: <0-100>
risk_factors: <0-100>"""

    response = _llm_call(prompt)
    if not response:
        return "", [], {}

    # Strip thinking traces from qwen3
    response = re.sub(r'<think>.*?</think>', '', response, flags=re.DOTALL).strip()

    # Parse queries and scores
    queries = []
    in_queries = False
    in_scores = False
    summary_parts = []
    in_summary = False
    scores = {}
    for line in response.splitlines():
        stripped = line.strip()
        if stripped.startswith("SUMMARY:"):
            in_summary = True
            in_queries = False
            in_scores = False
            summary_parts.append(stripped[len("SUMMARY:"):].strip())
        elif stripped.startswith("GAPS:"):
            in_summary = False
            in_queries = False
            in_scores = False
        elif stripped.startswith("QUERIES:"):
            in_summary = False
            in_queries = True
            in_scores = False
        elif stripped.startswith("SCORES:"):
            in_summary = False
            in_queries = False
            in_scores = True
        elif in_queries and re.match(r"^\d+\.", stripped):
            q = re.sub(r"^\d+\.\s*", "", stripped).strip()
            if q and len(q) > 5:
                queries.append(q)
        elif in_scores and ":" in stripped:
            parts = stripped.split(":", 1)
            key = parts[0].strip()
            try:
                val = int(re.search(r'\d+', parts[1]).group())
                scores[key] = min(100, max(0, val))
            except (AttributeError, ValueError):
                pass
        elif in_summary and stripped:
            summary_parts.append(stripped)

    summary = " ".join(summary_parts).strip()
    avg_score = round(sum(scores.values()) / len(scores)) if scores else 0
    logger.info(
        f"[Research] Round {round_num} reflection → {len(queries)} queries | "
        f"scores: {scores} (avg={avg_score}%)"
    )
    return summary, queries[:QUERIES_PER_ROUND], scores


# ── Final synthesis ────────────────────────────────────────────────────────────

def _synthesize(
    all_context: str,
    company_name: str,
    industry: str,
    fin_snapshot: dict,
) -> str:
    fin_sum = _fin_summary(fin_snapshot)

    prompt = f"""You are a senior credit risk analyst. Using the research below (LLM parametric knowledge + multi-round web research), write a comprehensive Research Brief for a Credit Appraisal Memorandum.

The research includes:
- [LLM WIKI] sections: the model's parametric training knowledge — broad background, use for context
- Web search results: live facts, recent news, current ratings — prioritise these over LLM Wiki when they conflict

Company: {company_name}
Industry: {industry} (India)
3-Year Financial Snapshot:
{fin_sum}

Write exactly these 7 sections. Be SPECIFIC — cite actual facts, names, figures, and dates.
Do NOT fabricate figures. Say about a named person only what the web results say: never call anyone deceased
("the late"), ill, arrested or convicted unless a web result states it. Mark anything from LLM Wiki (not web-confirmed) as "(from LLM knowledge — verify)".
Write "Not found" if nothing relevant was discovered.
Do NOT include any thinking tags or reasoning traces.

## Company Overview
(4-5 sentences: what the company does, core products/services, scale, geography, key customers/segments, incorporation history)

## Promoters & Management
(Promoter names, background, experience, governance quality. CRITICAL: report promoter holding %, any pledging of shares, SEBI actions, court cases, related party concerns)

## Recent Developments ({date.today().year - 2}–{date.today().year})
(Bullet list: order wins, capacity additions, acquisitions, leadership changes, debt restructuring, strategic partnerships, regulatory events)

## Industry Context & Outlook
(Market size, CAGR, India-specific demand drivers, headwinds/tailwinds, commodity sensitivity, regulatory environment)

## Competitive Landscape
(Named competitors, market position, customer concentration, pricing power, barriers to entry)

## Credit & Risk Signals
(CRITICAL for credit risk assessment — report ANY of these found:
- Credit ratings: agency, rating, outlook, any upgrades/downgrades
- Default history, NPA classification, debt restructuring
- Promoter share pledging percentage
- Legal disputes, regulatory penalties
- Contingent liabilities mentioned in filings
- Auditor qualifications or emphasis of matter
- Cheque bounces, overutilization of limits)

## Key External Risk Factors
(5 specific risks, quantified where possible: e.g. "₹X Cr exposure to Y commodity", "Z% revenue from single customer")

{UNTRUSTED_CONTENT_NOTICE}

---
ALL RESEARCH DATA (multi-round):
{all_context}"""

    result = _llm_call(prompt)
    if result:
        return result

    # Fallback: return raw context excerpt if Gemini unavailable
    return all_context[:3000]


# ── LLM Wiki lookup ───────────────────────────────────────────────────────────

def llm_wiki_lookup(company_name: str, sector: str) -> str:
    """
    Karpathy LLM-as-Wikipedia: query the model for its parametric knowledge
    about the company BEFORE any web search. Returns a structured wiki-style
    profile that seeds the research context.

    The LLM already knows well-known Indian listed companies — their business,
    promoters, group structure, sector dynamics, regulatory context — from training
    data. This gives instant, broad base knowledge that the DDG research loop then
    fills with recent/specific facts.
    """
    prompt = f"""You are an encyclopaedia of Indian business and finance.
Write a structured factual wiki profile for the company below, drawing ONLY on your training knowledge.
Mark facts you are uncertain about with "(unverified)". Write "Not known" for gaps.
Do NOT invent specific figures — use ranges or qualitative descriptions if unsure.

COMPANY: {company_name}
SECTOR: {sector}

Write exactly these sections:

## Business Overview
(What the company does: core products/services, revenue streams, scale, geographic footprint,
year of incorporation, listing exchange. 4-5 sentences.)

## Group Structure & Promoters
(Parent group if any, key promoters/founders and their background, promoter holding %
and any known pledging. Key subsidiaries and associates.)

## Management
(MD/CEO name and tenure, key board members, management track record, any governance concerns known.)

## Industry Position
(Market position — leader/challenger/niche. Named key competitors. Customer segments.
Known key clients if any. Entry barriers in this sector.)

## Sector Dynamics — {sector}
(India-specific: market size, growth rate, key demand drivers, regulatory environment,
input cost pressures, government policy tailwinds/headwinds, recent sector events.)

## Known Credit & Risk Signals
(Any known credit ratings — agency and rating. History of defaults, restructuring, NPA.
Promoter pledging. Material legal cases. Major contingent liabilities. Auditor changes.)

## Recent Developments
(Bullet points: major expansions, acquisitions, leadership changes, order wins, funding rounds,
any negative events in the last few years that you are aware of.)

Be concise. Each section: 3-5 sentences or bullet points."""

    result = _llm_call(prompt)
    if not result:
        return ""
    # Strip any thinking traces
    result = re.sub(r'<think>.*?</think>', '', result, flags=re.DOTALL).strip()
    logger.info(f"[LLM Wiki] Generated profile for {company_name} ({len(result)} chars)")
    return result


# ── Main entry point ───────────────────────────────────────────────────────────

def run_research(
    company_name: str,
    industry: str = "Manufacturing",
    financials_snapshot: Dict[str, Any] = None,
) -> Dict[str, Any]:
    """
    Seed searches (and the model's own background, at the same time), then up to
    MAX_ROUNDS of "what is still missing?" searches while time allows, then a brief.

    Returns: {brief, sources, queries_run}. The brief is empty when the web returned
    nothing: background knowledge alone must not be shown as research.
    """
    financials_snapshot = financials_snapshot or {}
    started = time.monotonic()
    logger.info(f"[Research] Starting for: {company_name} | {industry}")

    web: List[str] = []
    sources: List[dict] = []
    queries_run: List[str] = []
    seen_urls: set = set()

    def search(queries: List[str]) -> None:
        """Run the queries side by side, then read the first few new pages side by side."""
        queries = [q for q in dict.fromkeys(_plain_query(q) for q in queries) if q and q not in queries_run]
        queries_run.extend(queries)
        fresh = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            for results in pool.map(_ddg_search, queries):
                for r in results:
                    if r["url"] in seen_urls:
                        continue
                    seen_urls.add(r["url"])
                    fresh.append(r)
                    sources.append({"title": r["title"], "url": r["url"]})
                    web.append(wrap_untrusted(f"[{r['title']}]\n{sanitize_web_content(r['snippet'])}", r["url"]))
            pages = fresh[:FULL_PAGES_PER_ROUND + 2]
            for r, text in zip(pages, pool.map(_fetch_page, [r["url"] for r in pages])):
                if len(text) > 300:
                    web.append(wrap_untrusted(f"FULL PAGE [{r['title']}]:\n{text}", r["url"]))

    this, last = date.today().year, date.today().year - 1
    with ThreadPoolExecutor(max_workers=1) as pool:
        wiki_job = pool.submit(llm_wiki_lookup, company_name, industry)
        search([
            f"{company_name} latest news {this}",
            f"{company_name} credit rating ICRA CRISIL CARE India Ratings {last} {this}",
            f"{company_name} litigation penalty SEBI default regulatory action {this}",
            f"{company_name} promoters management change shareholding pledge {this}",
        ])
        wiki = wiki_job.result()

    if not web:
        logger.warning(f"[Research] No web results for {company_name}")
        return {"brief": "", "sources": [], "queries_run": queries_run}

    def context() -> str:
        """Web findings first; the model's own background is trimmed and comes last."""
        text = "\n\n---\n\n".join(web)[:WEB_CONTEXT_CHARS]
        return text + (f"\n\n---\n\n[LLM WIKI — PARAMETRIC KNOWLEDGE]\n{wiki[:WIKI_CONTEXT_CHARS]}" if wiki else "")

    fin_sum = _fin_summary(financials_snapshot)
    round_summaries: List[str] = []
    scores: Dict[str, int] = {}
    for round_num in range(1, MAX_ROUNDS + 1):
        if time.monotonic() - started > ROUND_DEADLINE_SECONDS:
            logger.info("[Research] Time budget reached; writing the brief")
            break
        summary, next_queries, scores = _reflect(
            context_so_far=context(), company_name=company_name, industry=industry, fin_summary=fin_sum, round_num=round_num)
        if summary:
            round_summaries.append(f"Round {round_num}: {summary}")
        if not next_queries or (scores and sum(scores.values()) / len(scores) >= SCORE_EARLY_STOP):
            break
        search(next_queries)

    brief = _synthesize(context(), company_name, industry, financials_snapshot)
    logger.info(f"[Research] Done in {time.monotonic() - started:.0f}s — brief {len(brief)} chars, "
                f"{len(sources)} sources, {len(queries_run)} queries")
    return {
        "brief": brief,
        "sources": sources[:20],
        "queries_run": queries_run,
        "round_summaries": round_summaries,
        "research_completeness_score": round(sum(scores.values()) / len(scores)) if scores else 0,
        "dimension_scores": scores,
    }


def _plain_query(q: str) -> str:
    """Quoted phrases made the engine look for an exact match and return nothing."""
    return re.sub(r"\s+", " ", re.sub(r"[\"“”`*]", " ", q)).strip()
