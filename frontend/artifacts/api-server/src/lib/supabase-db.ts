/**
 * Supabase-based database adapter.
 * Replaces direct Drizzle/pg connection — uses Supabase REST API with service role key.
 */
import { createClient } from "@supabase/supabase-js";

const supabaseUrl = process.env.SUPABASE_URL!;
const supabaseKey = process.env.SUPABASE_SERVICE_ROLE_KEY!;

if (!supabaseUrl || !supabaseKey) {
  throw new Error("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set");
}

export const supabase = createClient(supabaseUrl, supabaseKey, {
  auth: { persistSession: false },
});

// ── Cases ─────────────────────────────────────────────────────────────────

export async function listCases(filters?: { status?: string; search?: string }) {
  let query = supabase.from("cases").select("*").order("updated_at", { ascending: false });
  if (filters?.status) query = query.eq("status", filters.status);
  if (filters?.search) query = query.ilike("borrower_name", `%${filters.search}%`);
  const { data, error } = await query;
  if (error) throw error;
  return data ?? [];
}

/**
 * PostgREST reports "0 rows" from `.single()` as an *error* (code PGRST116)
 * rather than a null result. Callers therefore have to tell a genuinely absent
 * row apart from a database that is simply unreachable — collapsing the two
 * made an outage look like a deleted case.
 */
export function isMissingRow(err: unknown): boolean {
  if (typeof err !== "object" || err === null) return false;
  return (err as Record<string, unknown>)["code"] === "PGRST116";
}

/**
 * `.catch(nullIfMissing)` on a lookup: yields null when the row genuinely does
 * not exist (so the route can answer 404) and rethrows everything else, so an
 * unreachable database surfaces as 503 instead of being disguised as a
 * deleted record.
 */
export function nullIfMissing(err: unknown): null {
  if (isMissingRow(err)) return null;
  throw err;
}

export async function getCase(id: number) {
  const { data, error } = await supabase.from("cases").select("*").eq("id", id).single();
  if (error) throw error;
  return data;
}

export async function createCase(values: Record<string, unknown>) {
  const { data, error } = await supabase.from("cases").insert(values).select().single();
  if (error) throw error;
  return data;
}

export async function updateCase(id: number, values: Record<string, unknown>) {
  const { data, error } = await supabase.from("cases").update(values).eq("id", id).select().single();
  if (error) throw error;
  return data;
}

export async function deleteCase(id: number) {
  const { error } = await supabase.from("cases").delete().eq("id", id);
  if (error) throw error;
}

// ── Memo Sections ─────────────────────────────────────────────────────────

export async function listSections(caseId: number) {
  const { data, error } = await supabase
    .from("memo_sections").select("*").eq("case_id", caseId).order("id");
  if (error) throw error;
  return data ?? [];
}

export async function updateSection(caseId: number, sectionKey: string, values: Record<string, unknown>) {
  const { data, error } = await supabase
    .from("memo_sections").update({ ...values, updated_at: new Date().toISOString() })
    .eq("case_id", caseId).eq("section_key", sectionKey).select().single();
  if (error) throw error;
  return data;
}

export async function insertSections(rows: Record<string, unknown>[]) {
  const { error } = await supabase.from("memo_sections").insert(rows);
  if (error) throw error;
}

export async function bulkUpdateSections(caseId: number, updates: { sectionKey: string; values: Record<string, unknown> }[]) {
  // Supabase returns errors instead of throwing. They were dropped here, so a failed
  // write was reported to the RM as "Draft ready" over the previous text.
  const results = await Promise.all(updates.map(({ sectionKey, values }) =>
    supabase.from("memo_sections")
      .update({ ...values, updated_at: new Date().toISOString() })
      .eq("case_id", caseId).eq("section_key", sectionKey)));
  const failed = results.find((r) => r.error);
  if (failed?.error) throw failed.error;
}

// ── Risk Flags ────────────────────────────────────────────────────────────

export async function listRiskFlags(caseId: number) {
  const { data, error } = await supabase.from("risk_flags").select("*").eq("case_id", caseId);
  if (error) throw error;
  return data ?? [];
}

/** Replace a case's flags with a fresh engine run. A flag of the same type that
 *  the RM already acknowledged keeps its acknowledgement and mitigation note —
 *  a regenerate must not silently erase a recorded review decision. */
export async function replaceRiskFlags(caseId: number, rows: Record<string, unknown>[]) {
  const prior = await listRiskFlags(caseId);
  const kept = new Map(prior.filter((f) => f.is_acknowledged || f.mitigation).map((f) => [f.risk_type, f]));
  rows = rows.map((r) => {
    const k = kept.get(r.risk_type as string);
    return k ? { ...r, is_acknowledged: k.is_acknowledged, mitigation: k.mitigation } : r;
  });
  const del = await supabase.from("risk_flags").delete().eq("case_id", caseId);
  if (del.error) throw del.error;
  if (rows.length === 0) return;
  const { error } = await supabase.from("risk_flags").insert(rows);
  if (error) throw error;
}

export async function updateRiskFlag(caseId: number, flagId: number, values: Record<string, unknown>) {
  const { data, error } = await supabase.from("risk_flags").update(values)
    .eq("case_id", caseId).eq("id", flagId).select().single();
  if (error) throw error;
  return data;
}

// ── Activity Log ──────────────────────────────────────────────────────────

export async function insertActivity(values: Record<string, unknown>) {
  const { error } = await supabase.from("activity_log").insert(values);
  if (error) throw error;
}

// ── Case Documents ────────────────────────────────────────────────────────

export async function listCaseDocuments(caseId: number) {
  const { data, error } = await supabase
    .from("case_documents").select("*").eq("case_id", caseId).order("created_at", { ascending: false });
  if (error) throw error;
  return data ?? [];
}

export async function insertCaseDocument(values: Record<string, unknown>) {
  const { data, error } = await supabase.from("case_documents").insert(values).select().single();
  if (error) throw error;
  return data;
}

export async function updateCaseDocument(id: number, values: Record<string, unknown>) {
  const { data, error } = await supabase.from("case_documents").update(values).eq("id", id).select().single();
  if (error) throw error;
  return data;
}

export async function deleteCaseDocument(id: number) {
  const { error } = await supabase.from("case_documents").delete().eq("id", id);
  if (error) throw error;
}

// ── Case Extracted Data ───────────────────────────────────────────────────

export async function getCaseExtractedData(caseId: number) {
  const { data, error } = await supabase
    .from("case_extracted_data").select("*").eq("case_id", caseId).maybeSingle();
  // No row is normal for a new case; an unreachable database is not "no data".
  if (error) throw error;
  return data ?? null;
}

// NOTE: This upsert only sets the columns present in `values` — other JSON columns are untouched.
// Concurrent writes to the same column (e.g. two research runs simultaneously) are NOT safe;
// callers that need read-modify-write (like run-research) must do so manually.
export async function upsertCaseExtractedData(caseId: number, values: Record<string, unknown>) {
  const { data, error } = await supabase
    .from("case_extracted_data")
    .upsert({ case_id: caseId, ...values, updated_at: new Date().toISOString() }, { onConflict: "case_id" })
    .select().single();
  if (error) throw error;
  return data;
}
