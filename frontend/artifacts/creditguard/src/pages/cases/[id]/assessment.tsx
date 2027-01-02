import type { CamSummary, MemoSection } from "@workspace/api-client-react";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

type Decision = NonNullable<CamSummary["decision"]>;

const STANCE: Record<Decision["stance"], { text: string; box: string }> = {
  supportable: { text: "text-foreground", box: "bg-card" },
  refer: { text: "text-warn", box: "bg-warn-bg" },
  not_supported: { text: "text-risk", box: "bg-risk-bg" },
  withheld: { text: "text-risk", box: "bg-risk-bg" },
};

function Points({ title, items }: { title: string; items: string[] }) {
  if (!items.length) return null;
  return (
    <div>
      <h3 className="text-[13px] font-semibold">{title}</h3>
      <ul className="mt-1 list-disc space-y-1 pl-5 text-[13px] text-foreground">{items.map((r) => <li key={r}>{r}</li>)}</ul>
    </div>
  );
}

/** What the rules concluded, whose accounts were used, and which figures to check. */
export function AssessmentPanel({ summary, sections }: { summary: CamSummary; sections: MemoSection[] }) {
  const { decision, entity, figure_check: check } = summary;
  if (!decision && !check) return null;
  const stance = decision ? STANCE[decision.stance] : null;
  const byKey = new Map(sections.map((s) => [s.sectionKey, s]));
  // Once the RM reviews the section, or edits the figure away, it is no longer outstanding.
  const toCheck = (check?.untraced ?? []).filter((u) => {
    const s = byKey.get(u.section);
    return s && !s.isReviewed && s.content.includes(u.figure);
  });
  const plain = (t: string) => t.replace(/[*`]/g, "").replace(/\u2011/g, "-").replace(/\s+/g, " ");
  // Same rule: a claim is settled once its section is reviewed or its sentence is rewritten.
  const claims = (check?.claims ?? []).filter((c) => {
    const s = byKey.get(c.section);
    return s && !s.isReviewed && plain(s.content).includes(c.excerpt.replace(/…$/, ""));
  });
  const misquoted = check?.mismatched ?? [];

  return (
    <section className={`mb-4 rounded-xl p-5 shadow-[var(--shadow)] ${stance?.box ?? "bg-card"}`} aria-label="Assessment">
      {decision && stance && (
        <>
          <h2 className={`max-w-[60ch] text-balance text-xl leading-snug ${stance.text}`}>{decision.headline}</h2>
          {(decision.reasons.length > 0 || decision.watch.length > 0 || !!summary.grade_caps?.length) && (
            <div className="mt-3 max-w-[75ch] space-y-3">
              <Points title="Reasons" items={decision.stance === "withheld" ? [] : decision.reasons} />
              <Points title="Points to watch" items={decision.watch} />
              <Points title="Limits on the internal grade" items={summary.grade_caps ?? []} />
            </div>
          )}
          <p className="mt-3 text-xs text-muted-foreground">Set by rules from the computed figures, not by the AI. The credit officer decides.</p>
        </>
      )}

      <dl className="mt-4 grid gap-x-8 gap-y-3 border-t border-border pt-4 text-[13px] sm:grid-cols-2">
        {entity && (
          <div>
            <dt className="text-muted-foreground">Accounts used</dt>
            <dd className={entity.status === "mismatch" ? "font-medium text-risk" : "text-foreground"}>
              {entity.url
                ? <a href={entity.url} target="_blank" rel="noreferrer" className="underline underline-offset-2">{entity.listed_name ?? entity.ticker}</a>
                : entity.listed_name ?? "Not recorded"}
              {entity.status === "mismatch" && " — not the borrower"}
              {entity.status === "partial" && " — similar name, confirm it is the borrower"}
              {entity.status === "unverified" && " — not checked against the borrower's name"}
            </dd>
          </div>
        )}
        {check && (
          <div>
            <dt className="text-muted-foreground">Figures in the AI commentary</dt>
            <dd>
              {check.checked - check.untraced.length} of {check.checked} found in the source data
              {toCheck.length > 0 && (
                <details className="mt-1">
                  <summary className="cursor-pointer font-medium text-warn">{toCheck.length} to check</summary>
                  <ul className="mt-2 space-y-2">
                    {toCheck.map((u) => (
                      <li key={`${u.section}-${u.figure}`}>
                        <a href={`#section-${u.section}`} className="font-medium">{u.figure}</a>
                        <span className="text-muted-foreground"> in {byKey.get(u.section)?.sectionTitle}: “{u.excerpt}”</span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {claims.length > 0 && (
                <details className="mt-1">
                  <summary className="cursor-pointer font-medium text-warn">
                    {claims.length} statement{claims.length === 1 ? " does" : "s do"} not match the accounts
                  </summary>
                  <ul className="mt-2 space-y-2">
                    {claims.map((c) => (
                      <li key={`${c.section}-${c.issue}`}>
                        <a href={`#section-${c.section}`} className="font-medium">{c.issue}</a>
                        <span className="text-muted-foreground"> in {byKey.get(c.section)?.sectionTitle}: “{c.excerpt}”</span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {misquoted.map((m) => (
                <div key={`${m.ratio}-${m.stated}`} className="mt-1 text-warn">{m.ratio} quoted as {m.stated}; computed {m.computed}</div>
              ))}
            </dd>
          </div>
        )}
      </dl>
    </section>
  );
}

/** Drafts made before the source company was recorded: say whose page was used. */
export function SourceNote({ ticker, url, borrower }: { ticker: string; url?: string; borrower: string }) {
  return (
    <div className="mb-4 rounded border border-warn/25 bg-warn-bg px-5 py-3 text-[13px]" role="note">
      This draft uses the accounts listed as {url ? <a href={url} target="_blank" rel="noreferrer">{ticker}</a> : ticker} on Screener.
      It was made before the source was checked against the borrower's name, so confirm that {ticker} is {borrower}, then regenerate.
    </div>
  );
}

export function SubmitDialog({ open, onOpenChange, unreviewed, openItems, otherCompany, onConfirm }: {
  open: boolean; onOpenChange: (o: boolean) => void; unreviewed: number; openItems: number; otherCompany?: string; onConfirm: () => void;
}) {
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Submit with work outstanding?</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <ul className="list-disc space-y-1 pl-5 text-left">
              {otherCompany && <li className="text-risk">The accounts belong to {otherCompany}, not this borrower.</li>}
              {unreviewed > 0 && <li>{unreviewed} section{unreviewed === 1 ? " has" : "s have"} not been reviewed.</li>}
              {openItems > 0 && <li>{openItems} pre-sanction item{openItems === 1 ? " is" : "s are"} still open.</li>}
            </ul>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Keep reviewing</AlertDialogCancel>
          <AlertDialogAction onClick={onConfirm}>Submit anyway</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
