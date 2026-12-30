// pdf.js, loaded only when a PDF is opened. The legacy build covers older browsers.
import * as pdfjs from "pdfjs-dist/legacy/build/pdf.mjs";
import workerUrl from "pdfjs-dist/legacy/build/pdf.worker.min.mjs?url";

pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;

// The memo uses the standard PDF fonts without embedding them, so the page supplies them.
const FONT_URLS = import.meta.glob<string>("../../node_modules/pdfjs-dist/standard_fonts/*.{ttf,pfb}", {
  query: "?url", import: "default", eager: true,
});

class FontFactory {
  async fetch({ filename }: { kind: string; filename: string }) {
    const url = Object.entries(FONT_URLS).find(([path]) => path.endsWith(`/${filename}`))?.[1];
    const res = url ? await fetch(url) : null;
    if (!res?.ok) throw new Error(`Unable to load ${filename}`);
    return new Uint8Array(await res.arrayBuffer());
  }
}

/** pdf.js takes ownership of the bytes, so pass a buffer nothing else needs. */
export function openPdf(data: ArrayBuffer) {
  return pdfjs.getDocument({ data, BinaryDataFactory: FontFactory, useWorkerFetch: false, useSystemFonts: false });
}

export const { TextLayer } = pdfjs;
