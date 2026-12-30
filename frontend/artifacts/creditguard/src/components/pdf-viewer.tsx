import { useEffect, useLayoutEffect, useRef, useState } from "react";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import type { PDFDocumentLoadingTask, PDFPageProxy } from "pdfjs-dist/legacy/build/pdf.mjs";
import { PiDownloadSimpleLight, PiMinusLight, PiPlusLight, PiSpinnerLight, PiXLight } from "react-icons/pi";
import { Button } from "@/components/ui/button";

type PdfLib = typeof import("@/lib/pdf");
type State =
  | { kind: "loading" }
  | { kind: "ready"; lib: PdfLib; pages: PDFPageProxy[] }
  // "display": the file arrived but could not be drawn, so it can still be downloaded.
  | { kind: "failed"; stage: "fetch" | "display" };

const ZOOMS = [0.5, 0.75, 1, 1.25, 1.5, 2, 3];
const MAX_FIT_WIDTH = 900;
const MAX_CANVAS_PIXELS = 12_000_000; // iOS Safari refuses canvases above about 16 million

/** Draws one page while it is near the screen and frees it once it is far away. */
function PdfPage({ lib, page, width, index, root }: {
  lib: PdfLib; page: PDFPageProxy; width: number; index: number; root: HTMLElement | null;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [near, setNear] = useState(false);
  const [failed, setFailed] = useState(false);
  const base = page.getViewport({ scale: 1 });
  const scale = width / base.width;
  const height = base.height * scale;

  useEffect(() => {
    if (!box.current || !root) return;
    const io = new IntersectionObserver(([e]) => setNear(e.isIntersecting), { root, rootMargin: "100% 0px" });
    io.observe(box.current);
    return () => io.disconnect();
  }, [root]);

  useEffect(() => {
    const el = box.current;
    if (!near || !el) return;
    setFailed(false);
    const viewport = page.getViewport({ scale });
    const ratio = Math.min(window.devicePixelRatio || 1, Math.sqrt(MAX_CANVAS_PIXELS / (viewport.width * viewport.height)));
    const canvas = document.createElement("canvas");
    canvas.width = Math.floor(viewport.width * ratio);
    canvas.height = Math.floor(viewport.height * ratio);
    canvas.className = "block h-full w-full";
    canvas.setAttribute("aria-hidden", "true");
    const text = document.createElement("div");
    text.className = "pdf-text";
    text.style.setProperty("--total-scale-factor", String(scale));
    el.replaceChildren(canvas, text);

    const drawing = page.render({ canvas, viewport, transform: [ratio, 0, 0, ratio, 0, 0] });
    const layer = new lib.TextLayer({ textContentSource: page.streamTextContent(), container: text, viewport });
    let live = true;
    drawing.promise.catch(() => { if (live) setFailed(true); });
    layer.render().catch(() => {}); // Only text selection is lost.
    return () => {
      live = false;
      drawing.cancel();
      layer.cancel();
      canvas.width = canvas.height = 0;
      el.replaceChildren();
    };
  }, [near, lib, page, scale]);

  return (
    <div className="relative mx-auto bg-white shadow-sm" style={{ width, height }} data-page={index + 1} role="region" aria-label={`Page ${index + 1}`}>
      <div ref={box} className="absolute inset-0" />
      {failed && <p className="absolute inset-x-0 top-8 px-6 text-center text-sm text-risk">This page could not be shown. Download the PDF to read it.</p>}
    </div>
  );
}

/** Shows a PDF from the API on the page, with a download button. Mount it to open it. */
export function PdfViewer({ url, title, filename, onClose }: {
  url: string; title: string; filename: string; onClose: () => void;
}) {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [slow, setSlow] = useState(false);
  const [file, setFile] = useState<Blob | null>(null);
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  const [fit, setFit] = useState(0);
  const [zoom, setZoom] = useState(1);
  const [current, setCurrent] = useState(1);
  const scrolled = useRef({ x: 0.5, y: 0 });

  useEffect(() => {
    const abort = new AbortController();
    let task: PDFDocumentLoadingTask | undefined;
    setState({ kind: "loading" });
    setSlow(false);
    setFile(null);
    const timer = setTimeout(() => setSlow(true), 8_000);
    (async () => {
      let stage: "fetch" | "display" = "fetch";
      try {
        const res = await fetch(url, { signal: abort.signal });
        if (!res.ok) throw new Error(String(res.status));
        const blob = await res.blob();
        if (abort.signal.aborted) return;
        setFile(blob);
        stage = "display";
        const lib = await import("@/lib/pdf");
        const data = await blob.arrayBuffer();
        if (abort.signal.aborted) return;
        task = lib.openPdf(data);
        const doc = await task.promise;
        const pages = await Promise.all(Array.from({ length: doc.numPages }, (_, i) => doc.getPage(i + 1)));
        if (!abort.signal.aborted) setState({ kind: "ready", lib, pages });
      } catch (e) {
        if (abort.signal.aborted) return;
        console.error("[pdf-viewer]", e);
        setState({ kind: "failed", stage });
      } finally {
        clearTimeout(timer);
      }
    })();
    return () => { abort.abort(); clearTimeout(timer); void task?.destroy(); };
  }, [url, attempt]);

  useLayoutEffect(() => {
    if (!scroller) return;
    const measure = () => {
      const s = getComputedStyle(scroller);
      setFit(Math.min(MAX_FIT_WIDTH, scroller.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight)));
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(scroller);
    return () => ro.disconnect();
  }, [scroller]);

  // Stay at the same place in the document when the page size changes.
  useLayoutEffect(() => {
    if (!scroller) return;
    scroller.scrollTop = scrolled.current.y * scroller.scrollHeight;
    scroller.scrollLeft = scrolled.current.x * scroller.scrollWidth - scroller.clientWidth / 2;
  }, [scroller, zoom, fit]);

  const onScroll = () => {
    if (!scroller) return;
    scrolled.current = {
      x: (scroller.scrollLeft + scroller.clientWidth / 2) / scroller.scrollWidth,
      y: scroller.scrollTop / scroller.scrollHeight,
    };
    const line = scroller.getBoundingClientRect().top + scroller.clientHeight / 3;
    const pages = [...scroller.querySelectorAll<HTMLElement>("[data-page]")];
    const at = pages.filter((p) => p.getBoundingClientRect().top <= line).pop();
    setCurrent(Number(at?.dataset.page ?? 1));
  };

  const download = () => {
    if (!file) return;
    const href = URL.createObjectURL(file);
    const a = document.createElement("a");
    a.href = href;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(href), 10_000);
  };

  const step = (by: 1 | -1) => setZoom((z) => ZOOMS[ZOOMS.indexOf(z) + by] ?? z);
  const ready = state.kind === "ready";

  return (
    <DialogPrimitive.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Content aria-describedby={undefined}
          className="fixed inset-0 z-50 flex flex-col bg-background focus:outline-none"
          onOpenAutoFocus={(e) => { e.preventDefault(); (e.currentTarget as HTMLElement).focus(); }}>
          <header className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-border bg-card px-4 py-2 sm:px-6">
            <DialogPrimitive.Title className="min-w-0 flex-1 truncate font-serif text-lg">{title}</DialogPrimitive.Title>
            <DialogPrimitive.Close asChild>
              <Button variant="outline" size="sm" className="sm:order-last"><PiXLight />Close</Button>
            </DialogPrimitive.Close>
            <div className="flex w-full items-center gap-1.5 empty:hidden sm:w-auto sm:gap-2">
              {ready && (
                <>
                  <span className="mr-auto whitespace-nowrap text-[13px] tabular-nums text-muted-foreground sm:mr-3">Page {current} of {state.pages.length}</span>
                  <Button variant="outline" size="sm" aria-label="Zoom out" onClick={() => step(-1)} disabled={zoom === ZOOMS[0]}><PiMinusLight /></Button>
                  <Button variant="outline" size="sm" className="w-14 px-0 tabular-nums" aria-label={`Zoom ${zoom * 100}%. Fit to width`} onClick={() => setZoom(1)}>{zoom * 100}%</Button>
                  <Button variant="outline" size="sm" aria-label="Zoom in" onClick={() => step(1)} disabled={zoom === ZOOMS[ZOOMS.length - 1]}><PiPlusLight /></Button>
                </>
              )}
              {file && <Button size="sm" onClick={download}><PiDownloadSimpleLight />Download</Button>}
            </div>
          </header>
          <div ref={setScroller} onScroll={onScroll} tabIndex={0} aria-label="PDF pages" role="group"
            className="min-h-0 flex-1 overflow-auto px-3 py-4 focus-visible:outline-none sm:px-6 sm:py-6">
            {state.kind === "loading" && (
              <div className="flex h-full flex-col items-center justify-center gap-3 text-center" role="status">
                <PiSpinnerLight className="h-6 w-6 animate-spin text-muted-foreground" />
                <p className="text-sm font-medium">Preparing the PDF…</p>
                {slow && <p className="max-w-sm text-sm text-muted-foreground">The PDF engine is waking up. This can take about a minute.</p>}
              </div>
            )}
            {state.kind === "failed" && (
              <div className="flex h-full flex-col items-center justify-center gap-3 text-center" role="alert">
                <p className="text-sm font-medium">{state.stage === "fetch" ? "The PDF could not be prepared" : "The PDF could not be shown here"}</p>
                <p className="max-w-sm text-sm text-muted-foreground">
                  {state.stage === "fetch" ? "The engine may still be waking up. Try again in a minute." : "Download it to read it, or try again."}
                </p>
                <Button size="sm" variant="outline" onClick={() => setAttempt((n) => n + 1)}>Try again</Button>
              </div>
            )}
            {ready && fit > 0 && (
              <div className="mx-auto w-max space-y-4">
                {state.pages.map((p, i) => <PdfPage key={i} lib={state.lib} page={p} index={i} width={Math.floor(fit * zoom)} root={scroller} />)}
              </div>
            )}
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
