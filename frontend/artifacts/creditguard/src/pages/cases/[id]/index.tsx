import { useEffect, useState, useCallback, useMemo } from "react";
import { useParams, Link } from "wouter";
import {
  useGetCase,
  useUpdateCase,
  useListSections,
  useUpdateSection,
  useListRiskFlags,
  useGenerateMemo,
  useGetDataRoom,
  useGetCaseWorkspace,
  useRedraftSections,
  getGetCaseQueryKey,
  getListSectionsQueryKey,
  getListRiskFlagsQueryKey,
  getDataRoomQueryKey,
  getCaseWorkspaceQueryKey,
  MemoSection,
  type CamSummary,
  useGetAgentRun,
  useStartAgentRun,
  useCancelAgentRun,
  getAgentRunQueryKey,
  AGENT_ACTIVE,
  type AgentRun,
} from "@workspace/api-client-react";
import { useQueryClient } from "@tanstack/react-query";
import DataRoomTab, { hasFinancialData, type DataRoomPanel } from "./DataRoomTab";
import DrawingPowerCalculator from "./DrawingPowerCalculator";
import { PiLockSimpleLight, PiLockSimpleOpenLight, PiSpinnerLight, PiWarningLight } from "react-icons/pi";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { OutageState } from "@/components/outage-state";
import { isDataUnavailable } from "@/lib/query-state";
import { formatCr, formatDateTime, caseRef, facilityLabel } from "@/lib/format";
import { useToast } from "@/hooks/use-toast";
import { AssessmentPanel, SourceNote, SubmitDialog } from "./assessment";
import { Textarea } from "@/components/ui/textarea";
import { MarkdownView } from "@/components/markdown-view";
import { PdfViewer } from "@/components/pdf-viewer";

// ── Memorandum outline ─────────────────────────────────────────────────────

const GROUPS: { title: string; keys: string[] }[] = [
  { title: "Proposal", keys: ["executive_summary", "proposed_structure"] },
  { title: "Borrower", keys: ["business_profile", "group_organogram", "promoter_background", "industry_analysis"] },
  { title: "Financials", keys: ["financial_analysis", "sales_profitability", "leverage_debt", "working_capital_analysis", "interim_performance"] },
  { title: "Facility", keys: ["facility_assessment", "banking_arrangement", "peer_comparison"] },
  { title: "Risk & compliance", keys: ["contingent_rpt", "due_diligence", "risk_summary"] },
  { title: "Conclusion", keys: ["recommendation", "ews_checklist", "reference_check", "information_required"] },
];

type Status = { label: string; tone: "ok" | "warn" | "muted" };

function sectionStatus(s: MemoSection, groupVerified: boolean, failed = false): Status {
  if (failed) return { label: "Not drafted", tone: "warn" };
  if (s.isReviewed) return { label: "Reviewed", tone: "ok" };
  if (!s.content?.trim()) return { label: "Not drafted", tone: "muted" };
  if (s.sectionKey === "group_organogram" && !groupVerified) return { label: "Verify", tone: "warn" };
  if (s.sectionKey === "due_diligence") {
    const pending = (s.content.match(/Pending — RM/g) || []).length;
    if (pending) return { label: `${pending} pending`, tone: "warn" };
  }
  const open = (s.content.match(/\[RM to provide/g) || []).length;
  if (open) return { label: `${open} input${open === 1 ? "" : "s"}`, tone: "warn" };
  return { label: "Draft", tone: "muted" };
}

const TONE: Record<Status["tone"], string> = { ok: "text-ok", warn: "text-warn", muted: "text-muted-foreground" };

const CONFIDENCE: Record<string, { label: string; cls: string }> = {
  high: { label: "High confidence", cls: "border-ok/25 bg-ok-bg text-ok" },
  medium: { label: "Medium confidence", cls: "border-border bg-muted text-muted-foreground" },
  low: { label: "Low confidence — check carefully", cls: "border-warn/25 bg-warn-bg text-warn" },
};

function Chip({ children, className = "" }: { children: React.ReactNode; className?: string }) {
  return <span className={`inline-flex items-center rounded-[3px] border px-1.5 py-px text-xs ${className}`}>{children}</span>;
}

// ── One memo section, rendered as a document sheet ─────────────────────────

function SectionSheet({
  section, index, total, generatedAt, caseId, onSave, dpProps, failed, onRedraft, redrafting,
}: {
  section: MemoSection;
  index: number;
  total: number;
  generatedAt?: string;
  caseId: number;
  onSave: (id: number, key: string, data: Partial<Pick<MemoSection, "content" | "isReviewed" | "isLocked">>) => Promise<void>;
  dpProps?: React.ComponentProps<typeof DrawingPowerCalculator>;
  /** The last run could not draft this section's commentary. */
  failed?: boolean;
  onRedraft?: () => void;
  redrafting?: boolean;
}) {
  const [isEditing, setIsEditing] = useState(false);
  const [content, setContent] = useState(section.content);
  const { toast } = useToast();

  useEffect(() => { if (!isEditing) setContent(section.content); }, [section.content, isEditing]);

  const save = async (data: Partial<Pick<MemoSection, "content" | "isReviewed" | "isLocked">>, ok?: string) => {
    try {
      await onSave(caseId, section.sectionKey, data);
      if (ok) toast({ title: ok });
      return true;
    } catch {
      toast({ title: "Could not save. Please try again.", variant: "destructive" });
      return false;
    }
  };

  const conf = CONFIDENCE[section.confidence];
  const drafted = !!section.content?.trim();

  return (
    <article
      id={`section-${section.sectionKey}`}
      className="scroll-mt-24 panel px-4 pb-6 pt-5 shadow-[0_1px_2px_hsl(212_43%_13%/0.06)] sm:px-12 sm:pt-9"
    >
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>Section {index} of {total}</span>
        {section.isReviewed
          ? <Chip className="border-ok/25 bg-ok-bg text-ok">Reviewed</Chip>
          : drafted ? <Chip className="border-border">AI draft · not reviewed</Chip> : null}
        {conf && drafted && <Chip className={conf.cls}>{conf.label}</Chip>}
        {section.isLocked && <Chip className="border-border"><PiLockSimpleLight className="mr-1 h-3 w-3" />Locked — kept on regeneration</Chip>}
        {generatedAt && drafted && <span className="ml-auto">Generated {formatDateTime(generatedAt)}</span>}
      </div>
      <h2 className="mt-3 text-2xl text-foreground">{section.sectionTitle}</h2>

      {(failed || redrafting) && !section.isLocked && (
        <div className="mt-4 flex flex-wrap items-center gap-3 rounded border border-warn/25 bg-warn-bg px-4 py-3 text-sm" role="status">
          <PiWarningLight className="h-4 w-4 shrink-0 text-warn" />
          <p className="min-w-[12rem] flex-1 text-foreground">
            {redrafting ? "Redrafting this section…" : "The AI commentary for this section wasn't drafted — the AI service was busy. The tables below are complete."}
          </p>
          {onRedraft && (
            <Button size="sm" variant="outline" onClick={onRedraft} disabled={redrafting}>
              {redrafting ? <><PiSpinnerLight className="mr-2 h-4 w-4 animate-spin" />Redrafting</> : "Redraft this section"}
            </Button>
          )}
        </div>
      )}

      <div className="mt-5">
        {isEditing && !section.isLocked ? (
          <div className="rounded border border-input">
            <Textarea
              value={content}
              onChange={(e) => setContent(e.target.value)}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); save({ content }, "Section saved").then((ok) => ok && setIsEditing(false)); }
                if (e.key === "Escape") { setContent(section.content); setIsEditing(false); }
              }}
              className="min-h-[320px] resize-y rounded-none border-0 p-4 font-mono text-[13px] leading-relaxed focus-visible:ring-0"
              aria-label={`Edit ${section.sectionTitle}`}
              autoFocus
            />
            <div className="flex items-center justify-between gap-2 border-t bg-muted/50 px-3 py-2">
              <span className="text-xs text-muted-foreground">Markdown · ⌘S to save · Esc to cancel</span>
              <div className="flex gap-2">
                <Button size="sm" variant="ghost" onClick={() => { setContent(section.content); setIsEditing(false); }}>Cancel</Button>
                <Button size="sm" onClick={() => save({ content }, "Section saved").then((ok) => ok && setIsEditing(false))}>Save</Button>
              </div>
            </div>
          </div>
        ) : drafted ? (
          <MarkdownView content={section.content} variant="document" />
        ) : (
          <p className="text-sm text-muted-foreground">Not drafted yet. Generate the draft, or write this section yourself.</p>
        )}
        {dpProps && <div className="mt-6"><DrawingPowerCalculator {...dpProps} /></div>}
      </div>

      <div className="mt-7 flex flex-wrap items-center gap-2 border-t border-border pt-4">
        <Button size="sm" variant={section.isReviewed ? "outline" : "default"} onClick={() => save({ isReviewed: !section.isReviewed })} disabled={!drafted}>
          {section.isReviewed ? "Mark as not reviewed" : "Mark reviewed"}
        </Button>
        {!section.isLocked && !isEditing && <Button size="sm" variant="outline" onClick={() => setIsEditing(true)}>Edit text</Button>}
        <Button size="sm" variant="ghost" className="text-muted-foreground"
          onClick={() => save({ isLocked: !section.isLocked }, section.isLocked ? "Section unlocked" : "Section locked")}>
          {section.isLocked ? <><PiLockSimpleOpenLight className="mr-1.5 h-4 w-4" />Unlock</> : <><PiLockSimpleLight className="mr-1.5 h-4 w-4" />Lock</>}
        </Button>
      </div>
    </article>
  );
}

// ── Header pieces ──────────────────────────────────────────────────────────

type Step = { title: string; detail: string; state: "done" | "current" | "todo" };

function Stepper({ steps }: { steps: Step[] }) {
  return (
    <ol className="mt-5 grid grid-cols-2 border-t border-border text-xs sm:grid-cols-5">
      {steps.map((s, i) => (
        <li key={s.title} className={`-mt-px border-t-[3px] py-3 pr-3 ${s.state === "done" ? "border-ok" : s.state === "current" ? "border-primary" : "border-border"}`}>
          <div className={`font-semibold ${s.state === "current" ? "text-primary" : s.state === "todo" ? "text-muted-foreground" : "text-foreground"}`}>{i + 1} · {s.title}</div>
          <div className="text-muted-foreground">{s.detail}</div>
        </li>
      ))}
    </ol>
  );
}

const TONE_TEXT = { ok: "text-ok", warn: "text-warn", risk: "text-risk" } as const;

function Figure({ label, value, note, tone }: { label: string; value: string; note?: string; tone?: keyof typeof TONE_TEXT }) {
  return (
    <div className="border-b border-border px-4 py-3.5 xl:border-b-0 xl:border-r xl:last:border-r-0">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="mt-0.5 text-lg font-semibold tabular-nums tracking-[-0.01em] text-foreground">{value}</div>
      {note && <div className={`text-[11px] ${tone ? TONE_TEXT[tone] : "text-muted-foreground"}`}>{note}</div>}
    </div>
  );
}

const fx = (v?: number | null) => (v === null || v === undefined ? "—" : `${v.toFixed(2)}x`);
const fp = (v?: number | null) => (v === null || v === undefined ? "—" : `${v.toFixed(1)}%`);
const fcr = (v?: number | null) => (v === null || v === undefined ? "—" : `₹${Math.round(v).toLocaleString("en-IN")} Cr`);

function FiguresStrip({ s }: { s: CamSummary }) {
  const m = s.metrics || {};
  const growth = m.sales_growth;
  const agencies = s.rating ? s.rating.split(";").map((r) => r.split(":")[0].trim()).filter(Boolean) : [];
  const lt = s.rating ? (s.rating.split(";")[0].split(":")[1] || "").trim().split(" ")[0] : "";
  return (
    <div className="mb-4 grid grid-cols-2 panel sm:grid-cols-3 xl:grid-cols-6">
      <Figure label={`Revenue ${s.year ?? ""}`} value={fcr(m.sales)} note={growth != null ? `${growth >= 0 ? "+" : ""}${growth.toFixed(1)}% YoY` : undefined} tone={growth != null ? (growth >= 0 ? "ok" : "risk") : undefined} />
      {s.fi ? (
        <>
          <Figure label="Return on assets" value={fp(s.fi.roa)} note={`Return on equity ${fp(s.fi.roe)}`} />
          <Figure label="Net worth" value={fcr(m.net_worth)} />
          {s.fi.kind === "insurer"
            ? <Figure label="Solvency ratio" value="—" note="From the RM" />
            : <Figure label="Funds / net worth" value={fx(s.fi.gearing)} note={s.fi.nnpa != null ? `Net NPA ${s.fi.nnpa.toFixed(2)}%` : "Borrowings and deposits"} />}
        </>
      ) : (
        <>
      <Figure label="EBITDA margin" value={fp(m.ebitda_margin)} note={s.ebitda_margin_avg3 != null ? `${s.ebitda_margin_avg_label ?? "3-yr avg"} ${s.ebitda_margin_avg3.toFixed(1)}%` : undefined} />
      <Figure label="Total debt / EBITDA" value={fx(m.debt_ebitda)} note="Covenant ≤ 3.50x" tone={m.debt_ebitda != null && m.debt_ebitda > 3.5 ? "risk" : undefined} />
      <Figure label="DSCR (pro forma)" value={fx(m.dscr)} note="Benchmark ≥ 1.25x" tone={m.dscr != null && m.dscr < 1.25 ? "risk" : undefined} />
        </>
      )}
      <Figure label="External rating" value={lt || "—"} note={agencies.length ? agencies.join(", ") : "Not available"} />
      <Figure label="Internal grade" value={s.grade ?? "—"} note={s.grade_score != null ? `Score ${s.grade_score} / 100${s.grade_caps?.length ? ", limited by risk rules" : ""}` : s.fi ? "Not graded: lender or insurer" : undefined} tone={s.grade_caps?.length ? "warn" : undefined} />
    </div>
  );
}

function RailBox({ title, aside, children }: { title: string; aside?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="panel">
      <div className="flex items-baseline justify-between border-b border-border px-4 py-3">
        <h3 className="text-[13px] font-semibold">{title}</h3>
        {aside}
      </div>
      {children}
    </section>
  );
}

// ── Generation progress ────────────────────────────────────────────────────

const GENERATION_STAGES = [
  { at: 0, label: "Validating financial data" },
  { at: 2, label: "Computing ratios and risk flags" },
  { at: 5, label: "Drafting the memorandum sections" },
  { at: 20, label: "Formatting tables and sources" },
];

function GenerationProgress({ startedAt }: { startedAt: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);
  const elapsed = Math.max(0, Math.floor((now - startedAt) / 1000));
  const stage = [...GENERATION_STAGES].reverse().find((s) => elapsed >= s.at) ?? GENERATION_STAGES[0];
  return (
    <div className="mb-4 rounded border border-primary/25 bg-card p-5" role="status" aria-live="polite">
      <div className="flex items-center justify-between gap-4">
        <div>
          <p className="text-sm font-medium">{elapsed > 45 ? "Still drafting" : stage.label}…</p>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {elapsed > 45 ? "Taking longer than usual — the AI engine may have been asleep, or a backup model is drafting. Up to 3 minutes." : "A full draft usually takes 20–40 seconds."}
          </p>
        </div>
        <span className="text-xs tabular-nums text-muted-foreground">{Math.floor(elapsed / 60)}:{String(elapsed % 60).padStart(2, "0")}</span>
      </div>
      <div className="mt-4 h-0.5 w-full overflow-hidden bg-primary/10"><div className="h-full w-1/3 animate-indeterminate bg-primary/70" /></div>
    </div>
  );
}

const AGENT_TOOL_LABEL: Record<string, string> = {
  resolve_entity: "Identified the borrower",
  search_filings: "Loaded financial statements",
  compute_ratios: "Computed ratios",
  check_risk_flags: "Checked risk flags",
  read_document: "Read the annual report",
  search_litigation: "Searched court and NCLT records",
  search_news: "Searched news",
  lookup_ratings: "Looked up credit ratings",
  ask_rm: "Listed questions for the RM",
  close_question: "Closed a question",
  finish: "Finished the investigation",
};

function AgentPanel({ run, onViewPdf, onCancel, cancelling, onRetry }: {
  run: AgentRun; onViewPdf: () => void; onCancel: () => void; cancelling: boolean; onRetry: () => void;
}) {
  const active = AGENT_ACTIVE.includes(run.status);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active]);
  const steps = run.steps ?? [];

  if (active) {
    const started = run.started_at ? new Date(run.started_at).getTime() : now;
    const elapsed = Math.max(0, Math.floor((now - started) / 1000));
    return (
      <div className="mb-4 rounded border border-primary/25 bg-card p-5" role="status" aria-live="polite">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-[14rem] flex-1">
            <p className="text-sm font-medium">
              {run.status === "queued" ? "AI agent queued" : run.status === "writing" ? "AI agent is writing the CAM" : "AI agent is investigating"}…
            </p>
            <p className="mt-0.5 text-xs text-muted-foreground">
              It works through the filings, annual report, ratings and court records, then drafts all 21 sections. Usually 10–20 minutes; you can leave this page.
              {run.stale ? " (Reconnecting to the agent…)" : ""}
            </p>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-xs tabular-nums text-muted-foreground">{Math.floor(elapsed / 60)}:{String(elapsed % 60).padStart(2, "0")}</span>
            <Button size="sm" variant="outline" onClick={onCancel} disabled={cancelling}>Cancel</Button>
          </div>
        </div>
        <div className="mt-4 h-0.5 w-full overflow-hidden bg-primary/10"><div className="h-full w-1/3 animate-indeterminate bg-primary/70" /></div>
        {steps.length > 0 && (
          <ol className="mt-4 space-y-1.5 text-xs">
            {steps.slice(-6).map((s) => (
              <li key={s.id} className="flex gap-3">
                <span className="w-8 shrink-0 font-mono text-muted-foreground">{s.id}</span>
                <span className="min-w-0">
                  <span className="font-medium text-foreground">{AGENT_TOOL_LABEL[s.tool] ?? s.tool.replace(/_/g, " ")}</span>
                  <span className="text-muted-foreground"> — {s.outcome}</span>
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
    );
  }

  if (run.status === "done") {
    const gate = run.checks?.decision_gate;
    const reasons = [...(gate?.knockouts ?? []), ...(gate?.cautions ?? [])];
    return (
      <div className={`mb-4 flex flex-wrap items-start gap-4 rounded border p-5 ${gate?.decision && gate.decision !== "clear" ? "border-warn/25 bg-warn-bg" : "border-border bg-card"}`} role="status">
        <div className="min-w-[14rem] flex-1">
          <p className="text-sm font-medium">
            {run.imported ? "This draft was written by the AI agent" : "AI agent finished — importing the CAM…"}
            {gate?.decision && gate.decision !== "clear" ? ` · Decision gate: ${gate.decision}` : ""}
          </p>
          <p className="mt-1 text-xs text-muted-foreground">
            {steps.length} investigation steps, {run.sources?.length ?? 0} sources cited
            {run.checks?.numeric_sentences_checked ? `, ${run.checks.numeric_sentences_flagged ?? 0} of ${run.checks.numeric_sentences_checked} figure sentences flagged for checking` : ""}
            {run.imported_at ? ` · Imported ${formatDateTime(run.imported_at)}` : ""}.
            {run.import_error ? ` ${run.import_error}` : ""}
          </p>
          {reasons.length > 0 && <ul className="mt-2 list-disc pl-5 text-xs text-foreground">{reasons.map((r) => <li key={r}>{r}</li>)}</ul>}
        </div>
        {run.imported && (
          <Button variant="outline" size="sm" onClick={onViewPdf}>View agent's PDF with sources</Button>
        )}
      </div>
    );
  }

  // failed / no_cam / cancelled
  return (
    <div className={`mb-4 flex flex-wrap items-start gap-4 rounded border p-5 ${run.status === "cancelled" ? "border-border bg-card" : "border-risk/25 bg-risk-bg"}`} role="alert">
      <PiWarningLight className={`mt-0.5 h-5 w-5 shrink-0 ${run.status === "cancelled" ? "text-muted-foreground" : "text-risk"}`} />
      <div className="min-w-[14rem] flex-1">
        <p className="text-sm font-medium">
          {run.status === "cancelled" ? "AI agent run cancelled" : run.status === "no_cam" ? "The AI agent wrote no CAM for this borrower" : "The AI agent run failed"}
        </p>
        {run.message && <p className="mt-1 text-sm text-muted-foreground">{run.message}</p>}
      </div>
      <Button size="sm" variant="outline" onClick={onRetry}>Run the agent again</Button>
    </div>
  );
}

// ── Page ───────────────────────────────────────────────────────────────────

export default function CaseDetail() {
  const params = useParams();
  const id = parseInt(params.id || "0", 10);
  const queryClient = useQueryClient();
  const { toast } = useToast();

  const { data: caseData, isLoading: caseLoading, isError: caseError, refetch: refetchCase, isFetching: caseFetching } =
    useGetCase(id, { query: { enabled: !!id, queryKey: getGetCaseQueryKey(id) } });
  const { data: sections, isLoading: sectionsLoading } =
    useListSections(id, { query: { enabled: !!id, queryKey: getListSectionsQueryKey(id) } });
  const { data: riskFlags } = useListRiskFlags(id, { query: { enabled: !!id, queryKey: getListRiskFlagsQueryKey(id) } });
  const { data: dataRoom } = useGetDataRoom(id);
  const { data: workspace, refetch: refetchWorkspace } = useGetCaseWorkspace(id);
  const { data: agentRun } = useGetAgentRun(id);
  const startAgent = useStartAgentRun();
  const cancelAgent = useCancelAgentRun();
  const agentActive = !!agentRun && AGENT_ACTIVE.includes(agentRun.status);
  // The agent run whose CAM is already on screen: a run that finishes while the page is open refreshes the memo once.
  const [agentShown, setAgentShown] = useState<string | undefined>(undefined);

  const updateSection = useUpdateSection();
  const updateCase = useUpdateCase();
  const generateMemo = useGenerateMemo();
  const redraftSections = useRedraftSections();
  const [generating, setGenerating] = useState(false);
  const [redrafting, setRedrafting] = useState<string[]>([]);
  // A failed run stays on screen with a retry until the next attempt. "connection"
  // means the browser lost the response — the server may still finish the draft.
  const [genError, setGenError] = useState<{ kind: "failed" | "connection"; message: string } | null>(null);
  const [startedAt, setStartedAt] = useState(0);
  const [tab, setTab] = useState<"memo" | "dataroom">("memo");
  const [roomPanel, setRoomPanel] = useState<DataRoomPanel>("financials");

  // Wake the free-tier AI engine as soon as a case opens (cold start ~50s).
  useEffect(() => { fetch(`${import.meta.env.VITE_API_URL || ""}/api/python-wake`).catch(() => {}); }, []);

  const summary = workspace?.summary ?? null;
  const hasContent = !!sections?.some((s) => s.content?.trim());
  const missingFinancials = dataRoom !== undefined && !hasFinancialData(dataRoom);
  // The ticker of the page the accounts came from. company_info.symbol held whatever was
  // typed, so an unlisted borrower was shown as "NSE: KALA PRIVATE LIMITED".
  const deepUrl = (dataRoom?.extractedData?.financials as { deep?: { url?: string } } | undefined)?.deep?.url;
  const symbol = summary?.entity?.ticker ?? deepUrl?.match(/\/company\/([^/]+)\//)?.[1] ?? "";
  const mismatch = summary?.entity?.status === "mismatch";
  const [pdf, setPdf] = useState<"memo" | "agent" | null>(null);
  const [confirmSubmit, setConfirmSubmit] = useState(false);

  const openRoom = (panel: DataRoomPanel) => { setRoomPanel(panel); setTab("dataroom"); window.scrollTo({ top: 0, behavior: "smooth" }); };

  const refreshMemo = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: getListSectionsQueryKey(id) }),
    queryClient.invalidateQueries({ queryKey: getGetCaseQueryKey(id) }),
    queryClient.invalidateQueries({ queryKey: getCaseWorkspaceQueryKey(id) }),
    queryClient.invalidateQueries({ queryKey: getListRiskFlagsQueryKey(id) }),
  ]);

  const reportPartial = (failed: string[], noun: string) => {
    if (failed.length) {
      toast({
        title: `${noun} — ${failed.length} section${failed.length === 1 ? "" : "s"} not drafted`,
        description: "The AI service was busy. Use “Redraft” on those sections to try them again.",
        variant: "destructive",
      });
    } else {
      toast({ title: noun, description: "Review each section before submitting." });
    }
  };

  useEffect(() => {
    if (!agentRun) return;
    const imported = agentRun.imported && agentRun.job_id ? agentRun.job_id : "";
    if (agentShown === undefined) { setAgentShown(imported); return; }
    if (imported && imported !== agentShown) {
      setAgentShown(imported);
      refreshMemo();
      toast({ title: "AI agent CAM ready", description: "The agent's draft replaced the unlocked sections. Review each section before submitting." });
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentRun?.imported, agentRun?.job_id]);

  const handleAgent = async () => {
    try {
      await startAgent.mutateAsync({ caseId: id });
      await queryClient.invalidateQueries({ queryKey: getAgentRunQueryKey(id) });
      setTab("memo");
      toast({ title: "AI agent started", description: "It reads the filings, annual report, ratings and court records, then drafts the CAM. This takes 10–20 minutes; you can leave this page." });
    } catch (e) {
      const data = e && typeof e === "object" && "data" in e ? (e as { data?: { error?: string } }).data : undefined;
      toast({ title: "Could not start the AI agent", description: data?.error || "The agent service is unreachable. Try again in a minute.", variant: "destructive" });
    }
  };

  const handleCancelAgent = async () => {
    try {
      await cancelAgent.mutateAsync({ caseId: id });
    } finally {
      await queryClient.invalidateQueries({ queryKey: getAgentRunQueryKey(id) });
    }
  };

  const handleGenerate = async () => {
    if (missingFinancials) { openRoom("financials"); return; }
    setTab("memo");
    setGenError(null);
    setStartedAt(Date.now());
    setGenerating(true);
    try {
      const result = await generateMemo.mutateAsync({ id }) as unknown as { failedSections?: string[] };
      await refreshMemo();
      reportPartial(result?.failedSections ?? [], "Draft ready");
    } catch (e) {
      const data = e && typeof e === "object" && "data" in e ? (e as { data?: { error?: string; code?: string } }).data : undefined;
      if (data?.code === "no_financial_data") {
        await queryClient.invalidateQueries({ queryKey: getDataRoomQueryKey(id) });
        openRoom("financials");
        toast({ title: "Add financials first", description: data.error, variant: "destructive" });
      } else if (!(e && typeof e === "object" && "status" in e)) {
        // No HTTP response at all: the connection dropped, not necessarily the run.
        setGenError({ kind: "connection", message: "The connection dropped while the draft was being written. The server may still finish it." });
      } else {
        setGenError({ kind: "failed", message: data?.error || (e instanceof Error ? e.message : "Could not reach the AI service.") });
      }
      await queryClient.invalidateQueries({ queryKey: getCaseWorkspaceQueryKey(id) });
    } finally {
      setGenerating(false);
    }
  };

  // Did a draft land after the dropped connection? Then the run actually succeeded.
  const checkForDraft = async () => {
    const r = await refetchWorkspace();
    const at = r.data?.summary?.generated_at;
    if (at && new Date(at).getTime() >= startedAt) {
      setGenError(null);
      await refreshMemo();
      reportPartial(r.data?.summary?.failed_sections ?? [], "Draft ready");
    } else {
      toast({ title: "Not finished yet", description: "No new draft yet. Check again in a minute, or retry." });
    }
  };

  const handleRedraft = async (keys: string[]) => {
    if (!keys.length || redrafting.length) return;
    setRedrafting(keys);
    try {
      const result = await redraftSections.mutateAsync({ caseId: id, sections: keys });
      await refreshMemo();
      reportPartial(result?.failedSections ?? [], keys.length === 1 ? "Section redrafted" : "Sections redrafted");
    } catch (e) {
      const data = e && typeof e === "object" && "data" in e ? (e as { data?: { error?: string } }).data : undefined;
      toast({ title: "Redraft failed", description: data?.error || "Could not reach the AI service. Try again in a minute.", variant: "destructive" });
      await queryClient.invalidateQueries({ queryKey: getCaseWorkspaceQueryKey(id) });
    } finally {
      setRedrafting([]);
    }
  };

  const handleUpdateSection = useCallback(async (caseId: number, sectionKey: string, data: Partial<Pick<MemoSection, "content" | "isReviewed" | "isLocked">>) => {
    await updateSection.mutateAsync({ id: caseId, sectionKey, data });
    queryClient.setQueryData(getListSectionsQueryKey(caseId), (old: MemoSection[] | undefined) =>
      old?.map((s) => (s.sectionKey === sectionKey ? { ...s, ...data } : s)));
    queryClient.invalidateQueries({ queryKey: getGetCaseQueryKey(caseId) });
  }, [updateSection, queryClient]);

  const setStatus = async (status: "draft" | "in_review" | "approved" | "rejected", msg: string) => {
    try {
      await updateCase.mutateAsync({ id, data: { status } });
      queryClient.invalidateQueries({ queryKey: getGetCaseQueryKey(id) });
      queryClient.invalidateQueries({ queryKey: getCaseWorkspaceQueryKey(id) });
      toast({ title: msg });
    } catch {
      toast({ title: "Could not update the case status.", variant: "destructive" });
    }
  };

  const ordered = useMemo(() => {
    const byKey = new Map((sections ?? []).map((s) => [s.sectionKey, s]));
    const known = GROUPS.flatMap((g) => g.keys).filter((k) => byKey.has(k)).map((k) => byKey.get(k)!);
    const rest = (sections ?? []).filter((s) => !GROUPS.some((g) => g.keys.includes(s.sectionKey)));
    return [...known, ...rest];
  }, [sections]);
  const reviewed = ordered.filter((s) => s.isReviewed).length;
  // Sections the last run couldn't draft (locked ones are the RM's own text — leave them).
  const failedKeys = (summary?.failed_sections ?? []).filter((k) => ordered.some((s) => s.sectionKey === k && !s.isLocked));
  // A failure from an earlier visit is read back from the audit trail, so the retry
  // survives a reload. Only the most recent run counts.
  const lastRun = workspace?.activity.find((a) => /^AI (generation|redraft)/.test(a.action));
  const shownError = genError ?? (lastRun?.action.startsWith("AI generation failed — ")
    ? { kind: "failed" as const, message: `${lastRun.action.replace("AI generation failed — ", "")} (${formatDateTime(lastRun.timestamp)})` }
    : null);
  const openItems = (summary?.info_requests ?? []).filter((r) => r.priority === "Before sanction");

  if (isDataUnavailable(caseError, caseLoading, caseData)) {
    return (
      <div className="mx-auto max-w-[1440px] p-8">
        <OutageState title="Can't load this case" description="The case is safe — the service is unreachable right now. This usually clears in a few minutes." onRetry={() => refetchCase()} isRetrying={caseFetching} />
      </div>
    );
  }
  if (caseLoading || !caseData) {
    return (
      <div className="mx-auto max-w-[1440px] space-y-6 p-8">
        <Skeleton className="h-10 w-80" />
        <Skeleton className="h-16 w-full" />
        <div className="grid gap-6 lg:grid-cols-[236px_1fr_320px]"><Skeleton className="h-96" /><Skeleton className="h-[600px]" /><Skeleton className="h-96" /></div>
      </div>
    );
  }

  const status = caseData.status;
  const steps: Step[] = [
    { title: "Data room", detail: missingFinancials ? "Financials needed" : "Financials and filings", state: missingFinancials ? "current" : "done" },
    { title: "AI draft", detail: summary?.generated_at ? `Generated ${formatDateTime(summary.generated_at)}` : hasContent ? "Drafted" : "Not generated", state: hasContent ? "done" : missingFinancials ? "todo" : "current" },
    { title: "RM review", detail: `${reviewed} of ${ordered.length} sections reviewed`, state: status !== "draft" ? "done" : hasContent ? "current" : "todo" },
    { title: "Credit officer", detail: status === "in_review" ? "In review" : status === "approved" ? "Approved" : status === "rejected" ? "Returned to RM" : "Not started", state: status === "approved" ? "done" : status === "in_review" || status === "rejected" ? "current" : "todo" },
    { title: "Sanction", detail: status === "approved" ? "Ready for sanction" : "—", state: status === "approved" ? "current" : "todo" },
  ];

  return (
    <div>
      <section className="band">
        <div className="mx-auto max-w-[1440px] px-4 pt-6 sm:px-8">
          <div className="text-xs text-muted-foreground">
            <Link href="/cases" className="text-muted-foreground hover:text-foreground">Cases</Link>
            <span className="mx-1.5">/</span>
            <span className="font-mono">{caseRef(caseData.id, caseData.createdAt)}</span>
          </div>
          <div className="mt-1.5 flex flex-wrap items-end gap-x-6 gap-y-4">
            <div className="min-w-0 flex-[1_1_520px]">
              <h1 className="text-[30px] leading-[1.15] text-foreground sm:text-[36px]">{caseData.borrowerName}</h1>
              <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[13px] text-muted-foreground">
                {symbol && <span className={mismatch ? "font-medium text-risk" : undefined}>{mismatch ? "Accounts of" : "Listed as"} {symbol}</span>}
                <span>{caseData.sector}</span>
                <span>Proposed: <strong className="font-semibold text-foreground">{facilityLabel(caseData.facilityType)} {formatCr(caseData.facilityAmount)}</strong></span>
                <span>RM: {caseData.rmName}</span>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <Button variant="outline" size="sm" onClick={handleAgent} disabled={agentActive || generating || startAgent.isPending}
                title="The AI agent investigates the borrower (filings, annual report, ratings, court records) and drafts the full CAM with cited sources">
                {agentActive ? <><PiSpinnerLight className="mr-2 h-4 w-4 animate-spin" />Agent investigating…</> : "Investigate with AI agent"}
              </Button>
              <Button variant="outline" size="sm" onClick={handleGenerate} disabled={generating || agentActive}>
                {generating ? <><PiSpinnerLight className="mr-2 h-4 w-4 animate-spin" />Drafting…</> : missingFinancials ? "Add financials first" : hasContent ? "Regenerate draft" : "Generate draft"}
              </Button>
              <Button variant="outline" size="sm" onClick={() => setPdf("memo")} disabled={!hasContent}>View PDF</Button>
              {status === "draft" && (
                <Button size="sm" disabled={!hasContent}
                  onClick={() => (reviewed < ordered.length || openItems.length || mismatch ? setConfirmSubmit(true) : setStatus("in_review", "Submitted for credit review"))}>
                  Submit for credit review
                </Button>
              )}
              {status === "in_review" && (
                <>
                  <Button size="sm" variant="outline" className="text-risk" onClick={() => setStatus("rejected", "Returned to the RM")}>Return to RM</Button>
                  <Button size="sm" onClick={() => setStatus("approved", "Memorandum approved")}>Approve memorandum</Button>
                </>
              )}
              {status === "rejected" && <Button size="sm" variant="outline" onClick={() => setStatus("draft", "Moved back to draft")}>Reopen as draft</Button>}
            </div>
          </div>
          <Stepper steps={steps} />
          <div className="flex gap-6 text-[13px]" role="tablist">
            {([["memo", "Memorandum"], ["dataroom", "Data room"]] as const).map(([k, label]) => (
              <button
                key={k}
                role="tab"
                aria-selected={tab === k}
                onClick={() => { if (k === "dataroom") setRoomPanel("financials"); setTab(k); }}
                className={`border-b-2 py-3 transition-colors ${tab === k ? "border-[hsl(195_70%_62%)] font-medium text-foreground" : "border-transparent text-muted-foreground hover:text-foreground"}`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </section>

      {tab === "dataroom" ? (
        <div className="mx-auto max-w-[1440px]">
          <DataRoomTab caseId={id} companyName={caseData.borrowerName} facilityType={caseData.facilityType} initialPanel={roomPanel} />
        </div>
      ) : (
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-start gap-6 px-4 pb-16 pt-6 sm:px-8">
          <aside className="hidden text-[13px] lg:sticky lg:top-20 lg:block lg:w-[236px] lg:flex-none" aria-label="Memorandum outline">
            <div className="text-[11px] font-semibold uppercase tracking-[0.06em] text-muted-foreground">Memorandum</div>
            {sectionsLoading ? <Skeleton className="mt-3 h-80" /> : GROUPS.map((g) => {
              const items = g.keys.map((k) => ordered.find((s) => s.sectionKey === k)).filter(Boolean) as MemoSection[];
              if (!items.length) return null;
              return (
                <div key={g.title}>
                  <div className="mb-1 mt-3 text-xs text-muted-foreground">{g.title}</div>
                  {items.map((s) => {
                    const st = sectionStatus(s, !!summary?.group_verified, failedKeys.includes(s.sectionKey));
                    return (
                      <a key={s.sectionKey} href={`#section-${s.sectionKey}`}
                        className="flex items-start justify-between gap-3 rounded-sm px-2 py-1 leading-snug text-foreground hover:bg-card hover:no-underline">
                        <span>{s.sectionTitle}</span>
                        <span className={`shrink-0 pt-px text-xs ${TONE[st.tone]}`}>{st.label}</span>
                      </a>
                    );
                  })}
                </div>
              );
            })}
          </aside>

          <div className="min-w-0 flex-[999_1_560px]">
            {hasContent && (
              <label className="sticky top-16 z-10 mb-4 flex items-center gap-3 rounded border border-border bg-card px-3 py-2 text-[13px] lg:hidden">
                <span className="shrink-0 text-muted-foreground">Go to</span>
                <select className="min-h-9 min-w-0 flex-1 bg-transparent text-foreground" defaultValue=""
                  onChange={(e) => { document.getElementById(`section-${e.target.value}`)?.scrollIntoView(); e.target.value = ""; }}>
                  <option value="" disabled>Choose a section</option>
                  {ordered.map((s, i) => <option key={s.sectionKey} value={s.sectionKey}>{i + 1}. {s.sectionTitle}</option>)}
                </select>
              </label>
            )}
            {summary && <AssessmentPanel summary={summary} sections={ordered} />}
            {hasContent && summary && !summary.entity && symbol && <SourceNote ticker={symbol} url={deepUrl} borrower={caseData.borrowerName} />}
            {summary && <FiguresStrip s={summary} />}
            {missingFinancials && !hasContent && (
              <div className="mb-4 flex flex-wrap items-start gap-4 rounded border border-warn/25 bg-warn-bg p-5">
                <PiWarningLight className="mt-0.5 h-5 w-5 shrink-0 text-warn" />
                <div className="flex-1">
                  <p className="text-sm font-medium">Add financials before generating the draft</p>
                  <p className="mt-1 text-sm text-muted-foreground">Fetch them for a listed company, or upload annual reports or CMA data in the Data room.</p>
                </div>
                <Button size="sm" onClick={() => openRoom("financials")}>Open Data room</Button>
              </div>
            )}
            {generating && <GenerationProgress startedAt={startedAt} />}
            {agentRun && agentRun.status !== "none" && (
              <AgentPanel run={agentRun} onViewPdf={() => setPdf("agent")} onCancel={handleCancelAgent} cancelling={cancelAgent.isPending} onRetry={handleAgent} />
            )}
            {!generating && shownError && (
              <div className="mb-4 flex flex-wrap items-start gap-4 rounded border border-risk/25 bg-risk-bg p-5" role="alert">
                <PiWarningLight className="mt-0.5 h-5 w-5 shrink-0 text-risk" />
                <div className="min-w-[14rem] flex-1">
                  <p className="text-sm font-medium">{shownError.kind === "connection" ? "Lost connection while drafting" : hasContent ? "The last regeneration failed" : "The draft could not be generated"}</p>
                  <p className="mt-1 text-sm text-muted-foreground">
                    {shownError.message}
                    {shownError.kind === "failed" && hasContent ? " The memorandum below is the previous draft, unchanged." : ""}
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  {shownError.kind === "connection" && <Button size="sm" variant="outline" onClick={checkForDraft}>Check for the draft</Button>}
                  <Button size="sm" onClick={handleGenerate}>{hasContent ? "Retry regeneration" : "Retry"}</Button>
                </div>
              </div>
            )}
            {!generating && !shownError && failedKeys.length > 0 && (
              <div className="mb-4 flex flex-wrap items-start gap-4 rounded border border-warn/25 bg-warn-bg p-5" role="status">
                <PiWarningLight className="mt-0.5 h-5 w-5 shrink-0 text-warn" />
                <div className="min-w-[14rem] flex-1">
                  <p className="text-sm font-medium">{failedKeys.length} section{failedKeys.length === 1 ? "" : "s"} not drafted</p>
                  <p className="mt-1 text-sm text-muted-foreground">
                    The AI service was busy for {failedKeys.map((k) => ordered.find((s) => s.sectionKey === k)?.sectionTitle ?? k).join(", ")}.
                    {" "}Redrafting them leaves the rest of the memorandum as it is.
                  </p>
                </div>
                <Button size="sm" onClick={() => handleRedraft(failedKeys)} disabled={redrafting.length > 0}>
                  {redrafting.length ? <><PiSpinnerLight className="mr-2 h-4 w-4 animate-spin" />Redrafting…</> : `Redraft ${failedKeys.length === 1 ? "this section" : `these ${failedKeys.length} sections`}`}
                </Button>
              </div>
            )}
            {sectionsLoading ? (
              <div className="space-y-4"><Skeleton className="h-96" /><Skeleton className="h-96" /></div>
            ) : hasContent ? (
              <div className={`space-y-4 transition-opacity ${generating ? "pointer-events-none opacity-50" : ""}`}>
                {ordered.map((s, i) => (
                  <SectionSheet
                    key={s.id}
                    section={s}
                    index={i + 1}
                    total={ordered.length}
                    generatedAt={summary?.generated_at}
                    caseId={id}
                    onSave={handleUpdateSection}
                    failed={failedKeys.includes(s.sectionKey)}
                    redrafting={redrafting.includes(s.sectionKey)}
                    onRedraft={() => handleRedraft([s.sectionKey])}
                    dpProps={(caseData.facilityType === "working_capital" || caseData.facilityType === "overdraft") && s.sectionKey === "facility_assessment"
                      ? { proposedLimit: Math.round((caseData.facilityAmount ?? 0) / 1e7) } : undefined}
                  />
                ))}
              </div>
            ) : !generating && !shownError && (
              <div className="panel px-8 py-16 text-center">
                <h2 className="text-2xl">No draft yet</h2>
                <p className="mx-auto mt-2 max-w-md text-sm text-muted-foreground">
                  The draft is built from the Data room: financials, the latest annual report, peers and research. Every figure in it is traced to its source.
                </p>
                <Button className="mt-6" onClick={handleGenerate}>{missingFinancials ? "Add financials first" : "Generate draft"}</Button>
              </div>
            )}
          </div>

          <aside className="flex w-full flex-col gap-4 lg:sticky lg:top-20 lg:w-[320px] lg:flex-none">
            <RailBox title="Before sanction" aside={summary ? <span className={`text-xs font-medium ${openItems.length ? "text-warn" : "text-ok"}`}>{openItems.length ? `${openItems.length} open` : "None open"}</span> : undefined}>
              {summary ? (
                <>
                  <ul className="px-4 py-2 text-[13px]">
                    {openItems.slice(0, 5).map((r) => <li key={r.item} className="border-b border-border/70 py-1.5 last:border-0">{r.item}</li>)}
                    {!openItems.length && <li className="py-1.5 text-muted-foreground">All pre-sanction information is in.</li>}
                  </ul>
                  <div className="px-4 pb-3"><button onClick={() => openRoom("rm")} className="text-[13px] font-medium text-primary hover:underline">Open RM inputs</button></div>
                </>
              ) : <p className="px-4 py-3 text-[13px] text-muted-foreground">Listed here after the first draft.</p>}
            </RailBox>

            <RailBox title="Risk flags" aside={<Link href={`/cases/${id}/risks`} className="text-xs">Review</Link>}>
              {(riskFlags ?? []).length ? (riskFlags ?? []).slice(0, 4).map((r) => (
                <div key={r.id} className="border-b border-border/70 px-4 py-2.5 text-[13px] last:border-0">
                  <div className="flex justify-between gap-3">
                    <span className="font-medium">{r.riskType}</span>
                    <Chip className={r.severity === "high" ? "border-risk/25 bg-risk-bg text-risk" : r.severity === "medium" ? "border-warn/25 bg-warn-bg text-warn" : "border-border text-muted-foreground"}>
                      {r.severity === "high" ? "High" : r.severity === "medium" ? "Medium" : "Low"}
                    </Chip>
                  </div>
                  <div className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{r.description}</div>
                </div>
              )) : <p className="px-4 py-3 text-[13px] text-muted-foreground">{hasContent ? "No ratio-based risk flags." : "Computed with the draft."}</p>}
            </RailBox>

            {summary?.sources?.length ? (
              <RailBox title="Sources">
                <ol className="list-decimal py-2.5 pl-8 pr-4 text-xs text-muted-foreground">
                  {summary.sources.map((s) => (
                    <li key={s.label} className="py-0.5">{s.url ? <a href={s.url} target="_blank" rel="noreferrer">{s.label}</a> : s.label}</li>
                  ))}
                </ol>
              </RailBox>
            ) : null}

            <RailBox title="Audit trail">
              <ul className="px-4 py-2.5 text-xs text-muted-foreground">
                {(workspace?.activity ?? []).slice(0, 6).map((a, i) => (
                  <li key={i} className="flex gap-3 py-1">
                    <span className="shrink-0 tabular-nums">{formatDateTime(a.timestamp)}</span>
                    <span className="text-foreground/80">{a.action}{a.actor && a.actor !== "CreditGuard AI" ? ` · ${a.actor}` : ""}</span>
                  </li>
                ))}
                {!workspace?.activity?.length && <li className="py-1">No activity yet.</li>}
              </ul>
            </RailBox>
          </aside>
        </div>
      )}
      {pdf && (
        <PdfViewer
          url={`${import.meta.env.VITE_API_URL || ""}/api/cases/${id}/${pdf === "agent" ? "agent/pdf" : "export-pdf"}`}
          title={`${caseData.borrowerName}: ${pdf === "agent" ? "agent's memorandum" : "credit memorandum"}`}
          filename={`CAM_${caseData.borrowerName.replace(/[^a-zA-Z0-9]+/g, "_")}${pdf === "agent" ? "_agent" : ""}.pdf`}
          onClose={() => setPdf(null)}
        />
      )}
      <SubmitDialog
        open={confirmSubmit}
        onOpenChange={setConfirmSubmit}
        unreviewed={ordered.length - reviewed}
        openItems={openItems.length}
        otherCompany={mismatch ? summary?.entity?.listed_name ?? undefined : undefined}
        onConfirm={() => setStatus("in_review", "Submitted for credit review")}
      />
    </div>
  );
}
