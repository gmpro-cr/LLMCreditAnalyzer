"""Is the company whose accounts we hold the borrower on the case? No I/O, no LLM.

Added after a memo for "Kala Private Limited" (unlisted) was drafted from Tatva
Chintan's accounts: a web search guessed the ticker and nothing compared names.
"""
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List

# Legal form and filler words that differ between a case and a listing page.
_FILLER = {"ltd", "limited", "pvt", "private", "plc", "llp", "inc", "co", "company", "corp", "corporation",
           "the", "and", "india", "indian"}


def _tokens(name: str) -> List[str]:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return [w for w in words if w not in _FILLER] or words


def name_match(case_name: str, listed_name: str) -> str:
    """'match' | 'partial' (one name extends the other: Tata Steel / Tata Steel
    Long Products) | 'mismatch' | 'unknown' (a name is missing)."""
    a, b = _tokens(case_name), _tokens(listed_name)
    if not a or not b:
        return "unknown"
    ja, jb = "".join(a), "".join(b)
    same = ja == jb or (min(len(ja), len(jb)) >= 8 and SequenceMatcher(None, ja, jb).ratio() >= 0.93)
    if same:
        # A private limited company is never the listed one, however alike the names.
        private = [bool(re.search(r"\b(private|pvt)\b", n, re.I)) for n in (case_name, listed_name)]
        return "partial" if private == [True, False] else "match"
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return "partial" if long_[:len(short)] == short else "mismatch"


def source_entity(company: str, financials: Dict[str, Any]) -> Dict[str, Any]:
    """The entity the statements came from and whether it is the borrower.

    Cases fetched before listed_name was recorded are 'unverified', unless the
    page address itself is known, which the RM can then check by eye."""
    ci = (financials or {}).get("company_info") or {}
    listed = ci.get("listed_name") or ""
    url = ((financials or {}).get("deep") or {}).get("url") or (financials or {}).get("screener_url") or ""
    m = re.search(r"/company/([^/]+)/", url)
    status = name_match(company, listed) if listed else "unverified"
    return {"listed_name": listed or None, "ticker": m.group(1) if m else None, "url": url or None, "status": status}
