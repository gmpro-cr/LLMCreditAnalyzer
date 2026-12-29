# CreditGuardAI trust pass — 2026-12-27
Branch feat/trust-pass. Evidence: read live memos 34 (Krsnaa), 37 (Kala), code review, UI + PDF captures.

## Findings -> fixes
1. WRONG BORROWER: no ticker -> DuckDuckGo fuzzy match; "Kala Private Limited" got Tatva Chintan (TATVA) accounts.
   -> resolve through Screener's own search + name match; never guess; record source entity; flag mismatch in memo + UI.
2. New-case flow drops the picked ticker, drafts BEFORE filings are fetched. -> fetch(ticker) -> research -> generate.
3. HARD-CODED "Approve": prompt orders it whenever RM inputs are pending. -> deterministic decision.py, headline not LLM-written.
4. Grade ignores flags (CG-1 with a high flag). -> transparent caps. Structural negative-WC flag (HUL/Hero) downgraded.
5. Flags see latest ratios only. -> trend flags: FCF, projected/stressed DSCR, debt jump, margin swing, debtor drift.
6. Maths: LC/BG amortised like a term loan; new TL priced at historic cost of debt; base case != table; small amounts print Nil.
7. Audit notes printed into the memo with false positives (Rs 311 Cr headroom). -> figure tracing, reported in the UI not the memo.
8. API: bulkUpdateSections drops errors; extracted-data outage reads as "no data"; json limit < rm-inputs limit; AR PDF downloaded and leaked on every fetch.
9. UI: UTC shown as IST on Pipeline; zoom blocked; deep link lost at sign-in; export has no progress; submit has no review gate.
10. PDF: no page numbers/running header; status always "AI Draft".
## Verify
pytest, typecheck, build, real local generation (Krsnaa, Kala, weak borrower), browser desktop+mobile, PDF render. No live case is modified. Push/deploy only with owner's OK.

## Addendum: multi-company review (user asked 2026-12-27)
Ran 8 listed companies through the portal path + 12 through the engine only. Fix, tests first:
1. Rate limits: retry, then fail with "source busy"; never a partial spread, never a silent standalone fallback. Unknown debt split / current ratio are "not available", not 0.
2. Lenders (Bajaj Finance, HDFC Bank, LIC HF): own metrics (borrowings+deposits, gearing, NII, ROA, NPA); no DSCR/EBITDA/MPBF/projections/grade; stance = refer to an FI assessment. Insurers: withheld from corporate ratios likewise.
3. Year-ends other than March; long/short periods annualised and disclosed.
4. Research: current years, unquoted queries, context budget so web findings reach the brief, financials passed, parallel queries, fewer rounds, time budget.
5. New case: sector auto-fill; research and accounts fetched at the same time.
6. Cash-rich borrower with weak projected DSCR: refer, not "not supported".
Rerun all companies and compare.
