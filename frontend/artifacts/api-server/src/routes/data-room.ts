import { Router } from "express";
import path from "path";
import multer from "multer";
import {
  listCaseDocuments,
  insertCaseDocument,
  updateCaseDocument,
  deleteCaseDocument,
  getCaseExtractedData,
  upsertCaseExtractedData,
  getCase,
  supabase,
  nullIfMissing,
} from "../lib/supabase-db.js";
import { PYTHON_URL, internalHeaders, wakePython } from "../lib/python.js";

const router = Router({ mergeParams: true });
// 25 MB — must match the Python engine's MAX_UPLOAD_BYTES so a file accepted
// here is not silently rejected downstream.
const upload = multer({ storage: multer.memoryStorage(), limits: { fileSize: 25 * 1024 * 1024 } });

// ── GET /api/cases/:id/data-room ───────────────────────────────────────────
router.get("/:id/data-room", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  try {
    const [docs, extracted] = await Promise.all([
      listCaseDocuments(id),
      getCaseExtractedData(id),
    ]);

    const checks = [
      docs.some((d: Record<string, unknown>) => d.doc_type === "annual_report"),
      !!(extracted?.research && (extracted.research as unknown[]).length > 0),
      !!(extracted?.peers && (extracted.peers as unknown[]).length > 0),
      docs.some((d: Record<string, unknown>) => d.doc_type === "shareholding"),
      docs.some((d: Record<string, unknown>) => d.doc_type === "rating_report"),
      docs.some((d: Record<string, unknown>) => d.doc_type === "organogram"),
      docs.some((d: Record<string, unknown>) => d.doc_type === "security"),
      docs.some((d: Record<string, unknown>) => d.doc_type === "industry_report"),
      docs.some((d: Record<string, unknown>) => d.doc_type === "annual_report" && !!(d.extracted_data as Record<string, unknown> | null)?.topics),
      docs.some((d: Record<string, unknown>) => d.doc_type === "rm_inputs"),
    ];
    const completeness = Math.round((checks.filter(Boolean).length / checks.length) * 100);

    return res.json({ documents: docs, extractedData: extracted, completeness });
  } catch (e) {
    return res.status(500).json({ error: "Failed to load data room" });
  }
});

// ── POST /api/cases/:id/data-room/fetch-reports ───────────────────────────
// Sources financials from Screener.in (via the Python engine's /public-data/fetch),
// not BSE's filed-PDF API — BSE's AnnualReports endpoint now 302s to an error page
// (confirmed 2026-08-26: it's moved/deprecated), so every fetch failed regardless of
// company. Screener's company page already has structured multi-year P&L/BS/CF data,
// no PDF download or LLM extraction needed.
router.post("/:id/data-room/fetch-reports", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const { symbol, companyName } = req.body;
  if (!symbol) return res.status(400).json({ error: "symbol is required" });

  const c = await getCase(id).catch(nullIfMissing);
  if (!c) return res.status(404).json({ error: "Case not found" });

  if (!await wakePython()) {
    return res.status(503).json({ error: "AI engine is starting up. Please try again in a minute.", code: "upstream_unavailable" });
  }

  let pyRes: Response;
  try {
    pyRes = await fetch(`${PYTHON_URL()}/public-data/fetch`, {
      method: "POST",
      headers: internalHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ symbol, company_name: companyName || "", industry: c.sector || "Manufacturing" }),
      signal: AbortSignal.timeout(120_000),
    });
  } catch (e: unknown) {
    return res.status(502).json({ error: `Python service unreachable: ${(e as Error).message}` });
  }

  if (pyRes.status === 503) {
    return res.status(503).json({ error: "Screener is limiting requests right now. Try again in a minute.", code: "source_busy" });
  }
  if (!pyRes.ok) {
    const err = await pyRes.text();
    return res.status(502).json({ error: `Financial data fetch failed: ${err}` });
  }

  const pyData = await pyRes.json() as {
    screener_financials?: {
      profit_loss?: { years?: string[] };
      screener_url?: string;
      annual_reports?: { fiscal_year: string; title: string; url: string }[];
    };
    peers?: unknown[];
  };
  const screenerFinancials = pyData.screener_financials;
  const yearsFound = screenerFinancials?.profit_loss?.years || [];

  if (!screenerFinancials || yearsFound.length === 0) {
    return res.status(404).json({
      error: `No financial data found on Screener for "${companyName || symbol}". Try a different ticker or upload financial statements manually.`,
      code: "no_screener_data",
    });
  }

  try {
    // Don't wipe peers the RM curated by hand when Screener returns none.
    const fetchedPeers = pyData.peers || [];
    await upsertCaseExtractedData(id, {
      financials: screenerFinancials,
      ...(fetchedPeers.length > 0 ? { peers: fetchedPeers } : {}),
    });
  } catch (e) {
    console.error("[fetch-reports] DB error:", e);
    return res.status(500).json({ error: "Financial data fetched but failed to save. Please retry." });
  }

  // Record the source filings (BSE-hosted annual-report PDFs linked from
  // Screener) as Data Room documents. Links only — financials already come from
  // Screener, and parsing 15-20MB PDFs on the free-tier engine isn't viable.
  const reports = screenerFinancials.annual_reports || [];
  let reportsLinked = 0;
  try {
    const existing = await listCaseDocuments(id);
    const have = new Set(existing.filter((d) => d.doc_type === "annual_report").map((d) => d.fiscal_year));
    for (const r of reports) {
      if (have.has(r.fiscal_year)) continue;
      await insertCaseDocument({
        case_id: id, doc_type: "annual_report", filename: `${r.title} (BSE filing).pdf`,
        storage_path: r.url, fiscal_year: r.fiscal_year, source: "bse",
      });
      reportsLinked++;
    }
  } catch (e) {
    console.error("[fetch-reports] failed to record annual-report links:", e);
  }

  return res.json({ ok: true, source: "screener", yearsFound, reportsLinked, screenerUrl: screenerFinancials.screener_url });
});

// ── POST /api/cases/:id/data-room/analyse-annual-report ──────────────────
// Reads the latest linked BSE annual report and extracts credit facts (ratings,
// borrowings, contingent liabilities, related parties, auditor, board, business,
// industry) plus the group structure for the organogram. Results live on the
// annual-report document row; the group structure goes to `organogram` unless the
// RM has already verified one.
router.post("/:id/data-room/analyse-annual-report", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const c = await getCase(id).catch(nullIfMissing);
  if (!c) return res.status(404).json({ error: "Case not found" });

  const docs = await listCaseDocuments(id);
  const reports = docs
    .filter((d: Record<string, unknown>) => d.doc_type === "annual_report" && /^https:\/\//.test(String(d.storage_path)))
    .sort((a: Record<string, unknown>, b: Record<string, unknown>) => String(b.fiscal_year ?? "").localeCompare(String(a.fiscal_year ?? "")));
  const target = reports[0];
  if (!target) {
    return res.status(404).json({ error: "No annual-report filing linked. Run \"Fetch Reports\" first.", code: "no_annual_report" });
  }
  if (!await wakePython()) {
    return res.status(503).json({ error: "AI engine is starting up. Please try again in 30 seconds.", code: "upstream_unavailable" });
  }
  const extracted = await getCaseExtractedData(id);
  const fin = (extracted?.financials as Record<string, unknown>) || {};
  const promoterPct = Number(((fin.shareholding as Record<string, unknown>) || {}).promoter_holding_pct) || null;

  let pyRes: Response;
  try {
    pyRes = await fetch(`${PYTHON_URL()}/annual-report/analyse`, {
      method: "POST",
      headers: internalHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ url: target.storage_path, company_name: c.borrower_name, promoter_holding_pct: promoterPct }),
      signal: AbortSignal.timeout(300_000),
    });
  } catch (e: unknown) {
    return res.status(502).json({ error: `Annual-report analysis failed: ${(e as Error).message}` });
  }
  if (!pyRes.ok) {
    return res.status(502).json({ error: `Annual-report analysis failed: ${(await pyRes.text()).slice(0, 200)}` });
  }
  const py = await pyRes.json() as { annual_report?: Record<string, unknown>; group_structure?: Record<string, unknown> };
  const ar = py.annual_report || {};
  try {
    await updateCaseDocument(Number(target.id), { extracted_data: ar });
    const org = (extracted?.organogram as Record<string, unknown>) || {};
    const current = org.group_structure as Record<string, unknown> | undefined;
    if (py.group_structure && !current?.verified) {
      await upsertCaseExtractedData(id, { organogram: { ...org, group_structure: py.group_structure } });
    }
  } catch (e) {
    console.error("[analyse-annual-report] save failed:", e);
    return res.status(500).json({ error: "Analysis done but could not be saved. Please retry." });
  }
  const topics = Object.keys((ar.topics as Record<string, unknown>) || {});
  const entities = ((py.group_structure?.entities as unknown[]) || []).length;
  return res.json({ ok: true, fiscalYear: ar.fiscal_year ?? target.fiscal_year, pages: ar.pages, topics, entities });
});

// ── GET / PUT /api/cases/:id/data-room/rm-inputs ─────────────────────────
// Information only the RM has (facility terms, security, lenders, customers,
// due-diligence results). Stored as its own Data Room document row.
router.get("/:id/data-room/rm-inputs", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const docs = await listCaseDocuments(id);
  const doc = docs.find((d: Record<string, unknown>) => d.doc_type === "rm_inputs");
  return res.json({ inputs: (doc?.extracted_data as Record<string, unknown>) || {}, updatedAt: doc?.created_at ?? null });
});

router.put("/:id/data-room/rm-inputs", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const inputs = req.body?.inputs;
  if (!inputs || typeof inputs !== "object" || Array.isArray(inputs)) {
    return res.status(400).json({ error: "inputs must be an object" });
  }
  if (JSON.stringify(inputs).length > 200_000) return res.status(413).json({ error: "inputs too large" });
  try {
    const docs = await listCaseDocuments(id);
    const doc = docs.find((d: Record<string, unknown>) => d.doc_type === "rm_inputs");
    if (doc) {
      await updateCaseDocument(Number(doc.id), { extracted_data: inputs });
    } else {
      await insertCaseDocument({
        case_id: id, doc_type: "rm_inputs", filename: "RM inputs", storage_path: "",
        fiscal_year: null, extracted_data: inputs, source: "manual",
      });
    }
  } catch (e) {
    console.error("[rm-inputs] save failed:", e);
    return res.status(500).json({ error: "Failed to save RM inputs" });
  }
  return res.json({ ok: true });
});

// ── PUT /api/cases/:id/data-room/group-structure ─────────────────────────
// The RM's reviewed group structure (organogram source). Saving marks it verified.
router.put("/:id/data-room/group-structure", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const gs = req.body?.groupStructure as Record<string, unknown> | undefined;
  if (!gs || !Array.isArray(gs.entities)) return res.status(400).json({ error: "groupStructure.entities must be an array" });
  if ((gs.entities as unknown[]).length > 300) return res.status(413).json({ error: "too many entities" });
  try {
    const existing = await getCaseExtractedData(id);
    const org = (existing?.organogram as Record<string, unknown>) || {};
    await upsertCaseExtractedData(id, {
      organogram: { ...org, group_structure: { ...gs, verified: true, verified_at: new Date().toISOString(), source: gs.source || "rm" } },
    });
  } catch (e) {
    console.error("[group-structure] save failed:", e);
    return res.status(500).json({ error: "Failed to save group structure" });
  }
  return res.json({ ok: true });
});

// ── POST /api/cases/:id/data-room/run-research ────────────────────────────
router.post("/:id/data-room/run-research", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const c = await getCase(id).catch(nullIfMissing);
  if (!c) return res.status(404).json({ error: "Case not found" });

  if (!await wakePython()) {
    return res.status(503).json({ error: "AI engine is starting up. Please try again in a minute.", code: "upstream_unavailable" });
  }

  // Statements already in the case, or being fetched right now by fetch-reports, need not be scraped again.
  const before = await getCaseExtractedData(id);
  const hasFinancials = Array.isArray(
    ((before?.financials as Record<string, unknown> | null)?.profit_loss as Record<string, unknown> | undefined)?.years);

  let pyRes: Response;
  try {
    pyRes = await fetch(`${PYTHON_URL()}/research`, {
      method: "POST",
      headers: internalHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ company_name: c.borrower_name, sector: c.sector, fetch_financials: !hasFinancials && req.body?.skipFinancials !== true }),
      signal: AbortSignal.timeout(300_000),
    });
  } catch (e: unknown) {
    return res.status(502).json({ error: `Research service unreachable: ${(e as Error).message}` });
  }

  if (!pyRes.ok) {
    const errBody = await pyRes.text().catch(() => "");
    return res.status(502).json({ error: `Research service failed: ${errBody}` });
  }

  const pyData = await pyRes.json() as Record<string, unknown>;

  const existing = await getCaseExtractedData(id);
  const existingResearch: unknown[] = (existing?.research as unknown[]) || [];
  const brief = typeof pyData.brief === "string" ? pyData.brief : JSON.stringify(pyData.brief || "");
  const newItems: unknown[] = [{ content: brief, sources: pyData.sources, timestamp: new Date().toISOString() }];
  const merged = [...existingResearch, ...newItems];

  try {
    const upsertPayload: Record<string, unknown> = { research: merged };
    // If Screener returned multi-year financials, save them (only if we don't already have PDF-extracted data)
    if (pyData.financials && typeof pyData.financials === "object") {
      const fin = pyData.financials as Record<string, unknown>;
      const pl = fin.profit_loss as Record<string, unknown> | undefined;
      if (Array.isArray(pl?.years) && pl.years.length > 0) {
        const existingFin = (existing?.financials as Record<string, unknown>) || {};
        const existingPl = existingFin.profit_loss as Record<string, unknown> | undefined;
        // Only update if current financials don't already have multi-year data
        if (!Array.isArray(existingPl?.years)) {
          upsertPayload.financials = pyData.financials;
        }
      }
    }
    await upsertCaseExtractedData(id, upsertPayload);
  } catch (e) {
    return res.status(500).json({ error: "Failed to save research findings" });
  }
  return res.json({ ok: true, newItems: newItems.length, totalItems: merged.length });
});

// ── GET /api/cases/:id/data-room/peers ────────────────────────────────────
router.get("/:id/data-room/peers", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const c = await getCase(id).catch(nullIfMissing);
  if (!c) return res.status(404).json({ error: "Case not found" });

  const extracted = await getCaseExtractedData(id);
  const savedPeers = (extracted?.peers as unknown[]) || [];

  if (savedPeers.length === 0) {
    let pyRes: Response | null = null;
    try {
      pyRes = await fetch(
        `${PYTHON_URL()}/search-companies?q=${encodeURIComponent(c.sector)}&limit=5`,
        { headers: internalHeaders(), signal: AbortSignal.timeout(10_000) }
      );
    } catch {
      // ignore — return empty list
    }

    if (pyRes?.ok) {
      const suggestions = await pyRes.json() as unknown[];
      return res.json({ peers: suggestions.map((s: unknown) => ({ ...(s as object), confirmed: false, suggested: true })) });
    }
  }

  return res.json({ peers: savedPeers });
});

// ── PATCH /api/cases/:id/data-room/peers ─────────────────────────────────
router.patch("/:id/data-room/peers", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const { peers } = req.body;
  if (!Array.isArray(peers)) return res.status(400).json({ error: "peers must be an array" });
  try {
    await upsertCaseExtractedData(id, { peers });
  } catch (e) {
    return res.status(500).json({ error: "Failed to save peers" });
  }
  return res.json({ ok: true });
});

// ── POST /api/cases/:id/data-room/upload ─────────────────────────────────
router.post("/:id/data-room/upload", upload.single("file"), async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const fiscalYear: string | null = req.body.fiscalYear || null;

  if (!req.file) return res.status(400).json({ error: "No file uploaded" });

  const { buffer, originalname, mimetype } = req.file;

  // Sanitize to prevent path traversal
  const safeDocType = (req.body.docType || "other").replace(/[^a-zA-Z0-9_\-]/g, "");
  const safeFilename = path.basename(originalname).replace(/[^a-zA-Z0-9._\-]/g, "_");
  const storagePath = `case-${id}/${safeDocType}/${Date.now()}-${safeFilename}`;

  // Upload to Supabase Storage (best-effort — don't fail if bucket missing).
  const { error: uploadError } = await supabase.storage
    .from("case-documents")
    .upload(storagePath, buffer, { contentType: mimetype, upsert: false });
  if (uploadError) {
    console.warn("[upload] Supabase storage warning:", uploadError.message);
  }

  let extractedData: Record<string, unknown> | null = null;
  const isExtractable = mimetype === "application/pdf" ||
    originalname.toLowerCase().endsWith(".xlsx") ||
    originalname.toLowerCase().endsWith(".xls");
  const isOrganogram = safeDocType === "organogram";

  if (isOrganogram) {
    try {
      const formData = new FormData();
      formData.append("file", new Blob([new Uint8Array(buffer)], { type: mimetype }), originalname);
      if (req.body.companyName) formData.append("company_name", req.body.companyName);
      const pyRes = await fetch(`${PYTHON_URL()}/extract-organogram`, {
        method: "POST",
        headers: internalHeaders(),
        body: formData,
        signal: AbortSignal.timeout(60_000),
      });
      if (pyRes.ok) {
        extractedData = await pyRes.json() as Record<string, unknown>;
        await upsertCaseExtractedData(id, { organogram: extractedData });
      }
    } catch (e) {
      console.error("[upload] Organogram extraction failed:", e);
    }
  } else if (isExtractable) {
    try {
      const formData = new FormData();
      formData.append("file", new Blob([new Uint8Array(buffer)], { type: mimetype }), originalname);
      if (req.body.companyName) formData.append("company_name", req.body.companyName);
      const pyRes = await fetch(`${PYTHON_URL()}/extract`, {
        method: "POST",
        headers: internalHeaders(),
        body: formData,
        signal: AbortSignal.timeout(120_000),
      });
      if (pyRes.ok) {
        const d = await pyRes.json() as Record<string, unknown>;
        extractedData = d;
        if (["annual_report", "cma"].includes(safeDocType) && d.financials) {
          // Always update financials — each new upload may have more recent data
          await upsertCaseExtractedData(id, { financials: d.financials });
        }
      }
    } catch (e) {
      console.error("[upload] Extraction failed:", e);
    }
  }

  let doc: Record<string, unknown>;
  try {
    doc = await insertCaseDocument({
      case_id: id,
      doc_type: safeDocType,
      filename: originalname,
      storage_path: storagePath,
      fiscal_year: fiscalYear,
      extracted_data: extractedData,
      source: "manual",
    });
  } catch (e) {
    return res.status(500).json({ error: "Failed to save document record" });
  }

  return res.status(201).json(doc);
});

// ── DELETE /api/cases/:id/data-room/documents/:docId ─────────────────────
router.delete("/:id/data-room/documents/:docId", async (req, res) => {
  const docId = Number(req.params.docId);
  if (isNaN(docId)) return res.status(400).json({ error: "Invalid document id" });
  try {
    await deleteCaseDocument(docId);
  } catch (e) {
    return res.status(500).json({ error: "Failed to delete document" });
  }
  return res.status(204).send();
});

// ── POST /api/cases/:id/data-room/organogram-tree ─────────────────────────
router.post("/:id/data-room/organogram-tree", async (req, res) => {
  const id = Number(req.params.id);
  if (isNaN(id)) return res.status(400).json({ error: "Invalid case id" });
  const { tree, summary } = req.body;
  try {
    const existing = await getCaseExtractedData(id);
    const current = (existing?.organogram as Record<string, unknown>) || {};
    await upsertCaseExtractedData(id, { organogram: { ...current, manual_tree: tree, manual_summary: summary } });
  } catch (e) {
    return res.status(500).json({ error: "Failed to save organogram" });
  }
  return res.json({ ok: true });
});

export default router;
