import { PageHeader, PageBody } from "@/components/layout/PageHeader";
import { useState, useEffect, useRef } from "react";
import { useLocation } from "wouter";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import {
  PiSparkleLight,
  PiBuildingsLight,
  PiUserCircleLight,
  PiBriefcaseLight,
  PiFileTextLight,
  PiMagnifyingGlassLight,
  PiGlobeLight,
  PiTrendUpLight,
  PiChartBarLight,
  PiCheckCircleLight,
  PiSpinnerLight,
  PiXLight,
  PiCaretRightLight,
  PiDatabaseLight,
} from "react-icons/pi";
import {
  useCreateCase,
  useGenerateMemo,
  useFetchAnnualReports,
  useRunResearch,
  CreateCaseBodyFacilityType,
  searchCompanies,
  getCompanyPublicData,
  CompanySuggestion,
  CompanyPublicData,
} from "@workspace/api-client-react";
import { Link } from "wouter";

import { Button } from "@/components/ui/button";
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Separator } from "@/components/ui/separator";
import { useToast } from "@/hooks/use-toast";
import { formatCurrency } from "@/lib/format";

const formSchema = z.object({
  borrowerName: z.string().min(2, "Borrower name must be at least 2 characters"),
  cin: z.string().optional(),
  pan: z.string().optional(),
  facilityType: z.enum([
    "term_loan",
    "working_capital",
    "letter_of_credit",
    "bank_guarantee",
    "overdraft",
  ]),
  facilityAmount: z.coerce.number().min(100000, "Amount must be at least 1,00,000"),
  sector: z.string().min(2, "Sector is required"),
  rmName: z.string().min(2, "RM Name is required"),
});

function fmt(v: number | undefined | null, unit = "₹ Cr") {
  if (v == null) return "—";
  return `${v.toLocaleString("en-IN")} ${unit}`;
}

/** The server's own explanation, when it sent one. */
function apiError(e: unknown): string {
  const data = e && typeof e === "object" && "data" in e ? (e as { data?: { error?: string } }).data : undefined;
  return data?.error || "Open the case and try again in a minute.";
}

function pct(v: number | undefined | null) {
  if (v == null) return "—";
  return `${v > 0 ? "+" : ""}${v}%`;
}

function MetricPill({
  label,
  value,
}: {
  label: string;
  value: string | number | undefined | null;
}) {
  return (
    <div className="flex flex-col gap-0.5 min-w-0">
      <span className="text-[10px] text-muted-foreground uppercase tracking-wider font-medium whitespace-nowrap">
        {label}
      </span>
      <span className="text-sm font-semibold font-mono tabular-nums">
        {value ?? "—"}
      </span>
    </div>
  );
}

export default function NewCase() {
  const [, setLocation] = useLocation();
  const { toast } = useToast();
  const [isGenerating, setIsGenerating] = useState(false);

  const createCase = useCreateCase();
  const generateMemo = useGenerateMemo();
  const fetchAnnualReports = useFetchAnnualReports();
  const runResearch = useRunResearch();

  const [setupStep, setSetupStep] = useState<string>("");

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      borrowerName: "",
      cin: "",
      pan: "",
      facilityType: "term_loan",
      facilityAmount: 10000000,
      sector: "",
      rmName: "",
    },
  });

  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [suggestions, setSuggestions] = useState<CompanySuggestion[]>([]);
  const [isSuggestionsOpen, setIsSuggestionsOpen] = useState(false);
  const [isSearching, setIsSearching] = useState(false);
  const [searchFailed, setSearchFailed] = useState(false);
  const [searchAttempt, setSearchAttempt] = useState(0);
  const [isFetchingData, setIsFetchingData] = useState(false);
  const [selectedCompany, setSelectedCompany] = useState<CompanyPublicData | null>(null);
  const searchRef = useRef<HTMLDivElement>(null);
  // The name just picked: filling it in must not search again and reopen the list.
  const pickedName = useRef("");

  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(searchQuery), 350);
    return () => clearTimeout(t);
  }, [searchQuery]);

  useEffect(() => {
    if (!debouncedQuery || debouncedQuery.length < 2 || debouncedQuery === pickedName.current) {
      setSuggestions([]);
      setIsSuggestionsOpen(false);
      return;
    }
    let stale = false;
    setIsSearching(true);
    setSearchFailed(false);
    searchCompanies({ q: debouncedQuery })
      .then((data) => {
        if (stale) return;
        setSuggestions(data ?? []);
        setIsSuggestionsOpen(true);
      })
      .catch(() => {
        if (stale) return;
        setSuggestions([]);
        setSearchFailed(true);
        setIsSuggestionsOpen(true);
      })
      .finally(() => { if (!stale) setIsSearching(false); });
    return () => { stale = true; setIsSearching(false); };
  }, [debouncedQuery, searchAttempt]);

  useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (searchRef.current && !searchRef.current.contains(e.target as Node)) {
        setIsSuggestionsOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  async function handleSelectCompany(suggestion: CompanySuggestion) {
    setIsSuggestionsOpen(false);
    pickedName.current = suggestion.name;
    setSearchQuery(suggestion.name);
    setIsFetchingData(true);
    setSelectedCompany(null);

    try {
      const data = await getCompanyPublicData({ ticker: suggestion.ticker });
      setSelectedCompany(data);

      form.setValue("borrowerName", data.name || suggestion.name, {
        shouldValidate: true,
      });
      if (data.sector) {
        form.setValue("sector", data.industry || data.sector, {
          shouldValidate: true,
        });
      }
      if (data.cin) {
        form.setValue("cin", data.cin);
      }

      toast({
        title: "Public data loaded",
        description: `Fetched financials for ${data.name} from ${data.dataSource}.`,
      });
    } catch {
      toast({
        title: "Could not fetch data",
        description: "Falling back to manual entry. You can still proceed.",
        variant: "destructive",
      });
    } finally {
      setIsFetchingData(false);
    }
  }

  function clearCompany() {
    setSelectedCompany(null);
    setSearchQuery("");
    setSuggestions([]);
    form.setValue("borrowerName", "");
    form.setValue("sector", "");
    form.setValue("cin", "");
  }

  async function onSubmit(values: z.infer<typeof formSchema>) {
    try {
      setIsGenerating(true);

      setSetupStep("Creating case…");
      const newCase = await createCase.mutateAsync({ data: values });

      // Determine the ticker to use for BSE/Screener fetches
      const ticker = selectedCompany?.ticker ?? "";

      // Warm the free-tier engine once, up front, so the heavy calls below hit a
      // ready instance instead of each independently riding out the ~30-50s cold
      // start (which made the button appear stuck). If it can't wake, stop with a
      // clear message rather than spinning.
      setSetupStep("Waking AI engine (first run can take up to a minute)…");
      try {
        const wake = await fetch(`${import.meta.env.VITE_API_URL || ""}/api/python-wake`, {
          signal: AbortSignal.timeout(130_000),
        });
        if (!wake.ok) throw new Error("engine not ready");
      } catch {
        toast({
          title: "AI engine is starting up",
          description: "The analysis engine was idle and is waking. Your case was created — open it and click Generate in a minute.",
          variant: "destructive",
        });
        setIsGenerating(false);
        setSetupStep("");
        setLocation(`/cases/${newCase.id}`);
        return;
      }

      // The accounts come first: the draft is only as good as what is in the Data room.
      // The picked ticker used to be dropped here and the filings fetched after drafting,
      // so the engine guessed the company from its name.
      // Research needs only the name, so it runs alongside; it is the slower of the two.
      let problem = "";
      setSetupStep(ticker ? "Fetching accounts and researching the company…" : "Researching the company…");
      await Promise.all([
        ticker && fetchAnnualReports
          .mutateAsync({ caseId: newCase.id, symbol: ticker, companyName: values.borrowerName })
          .catch((e) => { problem = apiError(e); }),
        // Non-fatal: the draft says research is not available.
        runResearch.mutateAsync({ caseId: newCase.id, skipFinancials: !!ticker }).catch(() => undefined),
      ]);

      try {
        setSetupStep("Generating AI draft…");
        await generateMemo.mutateAsync({ id: newCase.id });
        toast({ title: "Case ready", description: "The memorandum is drafted. Review each section before submitting." });
      } catch (e) {
        // The case exists: open it, where the missing step can be done, instead of
        // reporting that it could not be created.
        toast({ title: "Case created, but not drafted yet", description: problem || apiError(e), variant: "destructive" });
      }

      setLocation(`/cases/${newCase.id}`);
    } catch {
      toast({
        title: "Error",
        description: "The case could not be created. Your entries are still here; try again.",
        variant: "destructive",
      });
      setIsGenerating(false);
      setSetupStep("");
    }
  }

  const history = selectedCompany?.financialHistory ?? [];

  return (
    <>
      <PageHeader
        width="max-w-4xl"
        crumbs={<><Link href="/cases" className="hover:underline">Cases</Link><span className="mx-1.5">/</span>New case</>}
        title="New case"
        subtitle="Identify the borrower and the proposed facility. Financials and filings are fetched in the next step."
      />
      <PageBody width="max-w-4xl" className="space-y-6">
      {/* .panel clips its content, which hid the company suggestions below the card's edge. */}
      <Card className="!overflow-visible">
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-base">
            <PiGlobeLight className="h-4 w-4 text-primary" />
            Find a listed company
            <Badge variant="outline" className="ml-2 text-[10px] py-0">NSE / BSE</Badge>
          </CardTitle>
          <CardDescription>
            Search for any publicly listed Indian company to auto-extract financial data from
            stock exchange disclosures.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <div ref={searchRef} className="relative">
            <div className="relative">
              <PiMagnifyingGlassLight className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
              {isSearching || isFetchingData ? (
                <PiSpinnerLight className="absolute right-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground animate-spin" />
              ) : searchQuery ? (
                <button
                  type="button"
                  onClick={clearCompany}
                  className="absolute right-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground hover:text-foreground"
                >
                  <PiXLight className="h-4 w-4" />
                </button>
              ) : null}
              <Input
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onFocus={() => suggestions.length > 0 && setIsSuggestionsOpen(true)}
                placeholder="Search company name or NSE/BSE ticker (e.g. Reliance, INFY)"
                className="pl-9 pr-9 bg-background"
              />
            </div>

            {isSuggestionsOpen && suggestions.length > 0 && (
              <div className="absolute z-50 top-full left-0 right-0 mt-1 bg-popover border rounded-lg shadow-lg overflow-hidden">
                {suggestions.map((s) => (
                  <button
                    key={s.ticker}
                    type="button"
                    onClick={() => handleSelectCompany(s)}
                    className="w-full flex items-center gap-3 px-4 py-3 text-left hover:bg-muted transition-colors border-b last:border-b-0"
                  >
                    <div className="h-8 w-8 rounded bg-primary/10 flex items-center justify-center flex-shrink-0">
                      <PiBuildingsLight className="h-4 w-4 text-primary" />
                    </div>
                    <div className="flex-1 min-w-0">
                      <div className="font-medium text-sm truncate">{s.name}</div>
                      <div className="text-xs text-muted-foreground">
                        {s.ticker}{" "}
                        {s.sector && (
                          <span className="ml-1 text-muted-foreground/70">· {s.sector}</span>
                        )}
                      </div>
                    </div>
                    <Badge
                      variant="outline"
                      className="text-[10px] flex-shrink-0"
                    >
                      {s.exchange}
                    </Badge>
                    <PiCaretRightLight className="h-4 w-4 text-muted-foreground flex-shrink-0" />
                  </button>
                ))}
              </div>
            )}

            {isSuggestionsOpen && debouncedQuery.length >= 2 && suggestions.length === 0 && !isSearching && (
              <div className="absolute z-50 top-full left-0 right-0 mt-1 bg-popover border rounded-lg shadow-md px-4 py-3 text-sm text-muted-foreground">
                {searchFailed ? (
                  <span role="alert">
                    Company search is unavailable right now.{" "}
                    <button type="button" onClick={() => setSearchAttempt((n) => n + 1)} className="font-medium text-primary underline underline-offset-2">
                      Search again
                    </button>{" "}
                    or fill in the details below.
                  </span>
                ) : (
                  <>No listed companies found for &ldquo;{debouncedQuery}&rdquo;. Try the NSE ticker, such as RELIANCE or INFY.</>
                )}
              </div>
            )}
          </div>

          {isFetchingData && (
            <div className="mt-4 flex items-center gap-2 text-sm text-muted-foreground">
              <PiSpinnerLight className="h-4 w-4 animate-spin text-primary" />
              Fetching public financials from stock exchange data…
            </div>
          )}

          {selectedCompany && !isFetchingData && (
            <div className="mt-4 space-y-4">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <div className="flex items-center gap-2">
                    <h3 className="font-semibold">{selectedCompany.name}</h3>
                    <Badge className="text-[10px] bg-emerald-500/10 text-emerald-600 border-emerald-500/30">
                      <PiCheckCircleLight className="h-3 w-3 mr-1" /> Data Loaded
                    </Badge>
                  </div>
                  <div className="text-xs text-muted-foreground mt-0.5 flex items-center gap-1">
                    <PiDatabaseLight className="h-3 w-3" />
                    {selectedCompany.dataSource} · as of{" "}
                    {new Date(selectedCompany.fetchedAt).toLocaleString("en-IN", {
                      day: "numeric",
                      month: "short",
                      year: "numeric",
                    })}
                  </div>
                </div>
                {selectedCompany.currentPrice && (
                  <div className="text-right">
                    <div className="text-lg font-bold font-mono">
                      ₹{selectedCompany.currentPrice.toLocaleString("en-IN")}
                    </div>
                    <div className="text-xs text-muted-foreground">{selectedCompany.ticker}</div>
                  </div>
                )}
              </div>

              {selectedCompany.description && (
                <p className="text-xs text-muted-foreground leading-relaxed line-clamp-2">
                  {selectedCompany.description}
                </p>
              )}

              <div className="grid grid-cols-3 sm:grid-cols-6 gap-4 p-3 bg-background/60 rounded-lg border">
                <MetricPill label="Market Cap" value={fmt(selectedCompany.marketCap)} />
                <MetricPill label="P/E Ratio" value={selectedCompany.peRatio} />
                <MetricPill label="P/B Ratio" value={selectedCompany.pbRatio} />
                <MetricPill label="D/E Ratio" value={selectedCompany.debtToEquity} />
                <MetricPill label="ROE" value={pct(selectedCompany.returnOnEquity)} />
                <MetricPill label="Net Margin" value={pct(selectedCompany.netProfitMargin)} />
              </div>

              {history.length > 0 && (
                <div>
                  <div className="flex items-center gap-2 mb-2">
                    <PiChartBarLight className="h-4 w-4 text-muted-foreground" />
                    <span className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
                      Financial History (₹ Crores)
                    </span>
                  </div>
                  <div className="overflow-x-auto">
                    <table className="w-full text-xs">
                      <thead>
                        <tr className="border-b">
                          <th className="text-left py-1.5 pr-4 font-medium text-muted-foreground">
                            FY
                          </th>
                          <th className="text-right py-1.5 px-3 font-medium text-muted-foreground">
                            Revenue
                          </th>
                          <th className="text-right py-1.5 px-3 font-medium text-muted-foreground">
                            EBITDA
                          </th>
                          <th className="text-right py-1.5 px-3 font-medium text-muted-foreground">
                            Net Profit
                          </th>
                          <th className="text-right py-1.5 pl-3 font-medium text-muted-foreground">
                            Total Assets
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {history.map((row) => (
                          <tr key={row.year} className="border-b last:border-b-0">
                            <td className="py-1.5 pr-4 font-medium">{row.year}</td>
                            <td className="text-right py-1.5 px-3 font-mono tabular-nums">
                              {row.revenue != null ? row.revenue.toLocaleString("en-IN") : "—"}
                            </td>
                            <td className="text-right py-1.5 px-3 font-mono tabular-nums">
                              {row.ebitda != null ? row.ebitda.toLocaleString("en-IN") : "—"}
                            </td>
                            <td
                              className={`text-right py-1.5 px-3 font-mono tabular-nums ${
                                row.netProfit != null && row.netProfit < 0
                                  ? "text-red-500"
                                  : "text-emerald-600"
                              }`}
                            >
                              {row.netProfit != null
                                ? row.netProfit.toLocaleString("en-IN")
                                : "—"}
                            </td>
                            <td className="text-right py-1.5 pl-3 font-mono tabular-nums">
                              {row.totalAssets != null
                                ? row.totalAssets.toLocaleString("en-IN")
                                : "—"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              <div className="flex flex-wrap gap-2 text-xs text-muted-foreground">
                {selectedCompany.sector && (
                  <span className="px-2 py-0.5 rounded bg-muted">
                    {selectedCompany.sector}
                  </span>
                )}
                {selectedCompany.industry && selectedCompany.industry !== selectedCompany.sector && (
                  <span className="px-2 py-0.5 rounded bg-muted">
                    {selectedCompany.industry}
                  </span>
                )}
                {selectedCompany.employees && (
                  <span className="px-2 py-0.5 rounded bg-muted">
                    {selectedCompany.employees.toLocaleString("en-IN")} employees
                  </span>
                )}
                {selectedCompany.website && (
                  <a
                    href={selectedCompany.website}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="px-2 py-0.5 rounded bg-muted hover:bg-muted/70 text-primary underline-offset-2 hover:underline"
                  >
                    {selectedCompany.website.replace(/^https?:\/\//, "")}
                  </a>
                )}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Form {...form}>
        <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-8">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-xl font-display tracking-tight">
                <PiBuildingsLight className="h-5 w-5 text-primary" />
                Borrower details
                {selectedCompany && (
                  <Badge
                    variant="outline"
                    className="ml-2 text-[10px] text-emerald-600 border-emerald-500/30"
                  >
                    Auto-filled
                  </Badge>
                )}
              </CardTitle>
              <CardDescription>
                Company identifiers and core information used to fetch external data.
              </CardDescription>
            </CardHeader>
            <CardContent className="grid grid-cols-1 md:grid-cols-2 gap-6">
              <FormField
                control={form.control}
                name="borrowerName"
                render={({ field }) => (
                  <FormItem className="md:col-span-2">
                    <FormLabel>Borrower name</FormLabel>
                    <FormControl>
                      <Input
                        placeholder="e.g. Reliance Industries Limited"
                        {...field}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="cin"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Corporate Identity Number (CIN)</FormLabel>
                    <FormControl>
                      <Input
                        placeholder="e.g. L25111MH1988PLC048925"
                        {...field}
                      />
                    </FormControl>
                    <FormDescription>Optional. Helps AI fetch MCA data.</FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="pan"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>PAN</FormLabel>
                    <FormControl>
                      <Input
                        placeholder="e.g. ABCDE1234F"
                        className="uppercase placeholder:normal-case"
                        {...field}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="sector"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Industry sector</FormLabel>
                    <FormControl>
                      <Input
                        placeholder="e.g. Manufacturing, IT, Healthcare"
                        {...field}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-xl font-display tracking-tight">
                <PiBriefcaseLight className="h-5 w-5 text-primary" />
                Proposed facility
              </CardTitle>
              <CardDescription>
                The credit facility parameters being proposed.
              </CardDescription>
            </CardHeader>
            <CardContent className="grid grid-cols-1 md:grid-cols-2 gap-6">
              <FormField
                control={form.control}
                name="facilityType"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Facility type</FormLabel>
                    <Select
                      onValueChange={field.onChange}
                      defaultValue={field.value}
                    >
                      <FormControl>
                        <SelectTrigger>
                          <SelectValue placeholder="Select facility type" />
                        </SelectTrigger>
                      </FormControl>
                      <SelectContent>
                        <SelectItem value="term_loan">Term Loan</SelectItem>
                        <SelectItem value="working_capital">
                          Working Capital
                        </SelectItem>
                        <SelectItem value="letter_of_credit">
                          Letter of Credit
                        </SelectItem>
                        <SelectItem value="bank_guarantee">
                          Bank Guarantee
                        </SelectItem>
                        <SelectItem value="overdraft">Overdraft</SelectItem>
                      </SelectContent>
                    </Select>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="facilityAmount"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Amount (INR)</FormLabel>
                    <FormControl>
                      <Input type="number" {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-xl font-display tracking-tight">
                <PiUserCircleLight className="h-5 w-5 text-primary" />
                Internal Details
              </CardTitle>
            </CardHeader>
            <CardContent>
              <FormField
                control={form.control}
                name="rmName"
                render={({ field }) => (
                  <FormItem className="max-w-md">
                    <FormLabel>Relationship manager</FormLabel>
                    <FormControl>
                      <Input placeholder="e.g. John Doe" {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </CardContent>
          </Card>

          <div className="flex justify-end gap-4">
            <Button variant="outline" type="button" asChild>
              <Link href="/cases">Cancel</Link>
            </Button>
            <Button
              type="submit"
              disabled={isGenerating}
              className="flex-1 bg-primary hover:bg-primary/90 text-primary-foreground sm:flex-none sm:min-w-[220px]"
            >
              {isGenerating ? (
                <>
                  <PiSpinnerLight className="mr-2 h-4 w-4 animate-spin" />
                  {setupStep || "Working…"}
                </>
              ) : (
                <>
                  <PiFileTextLight className="mr-2 h-4 w-4" />
                  Create case
                </>
              )}
            </Button>
          </div>
        </form>
      </Form>
      </PageBody>
    </>
  );
}
