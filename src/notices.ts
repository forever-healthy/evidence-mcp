import { fulltextCascade, isPermanent } from "./cascade.js";
import { settings } from "./config.js";
import { daysSince, headLine, renderAbstractMd, today, withCorrectionFiles, writeAtomic, writeMeta, type Meta } from "./entry.js";
import { existsSync } from "node:fs";
import type { EntryPaths } from "./layout.js";
import { fetchPubmedXml, parsePubmedXml } from "./pubmed.js";
import { errMsg, type Paper } from "./tiers/tier.js";

// The text of a paper's correction notices (#6). PubMed names a notice ("erratum_in", with the
// notice's own PMID since about 2015); its text is what says which figure, table or sentence was
// corrected. It is fetched like a paper — the notice's PubMed record, then the full-text sources
// with the notice's own acceptance rule (src/checks.ts checkNotice), else the record's abstract —
// and stored in the corrected paper's entry as <entry>-correction-<notice PMID>.md (src/entry.ts).
// No entry of its own is made for the notice.
//
// Counted on live, 2026-11-28: 348 papers with 380 notices; 279 with a PMID (all from 2015 on), 101
// with a citation alone (all up to 2014: no text is fetched for those); 146 of the 279 in PMC.
//
// What was tried is kept in the meta, one word per notice: corrections_fetched: "<date> <pmid>:<state> …"
//   stored  the text is in the entry
//   final   no source has it (every source's reason permanent): not tried again
//   retry   a source failed for now: tried again after retry_after_days
// A notice not named there has never been tried — every entry written before this, until it is added again.

type State = "stored" | "final" | "retry";
export function parseFetched(v: string | undefined): { date: string | null; states: Map<string, State> } {
  const [date, ...rest] = (v ?? "").split(/\s+/).filter(Boolean);
  const states = new Map<string, State>();
  for (const r of rest) { const m = /^(\d+):(stored|final|retry)$/.exec(r); if (m) states.set(m[1], m[2] as State); }
  return { date: date ?? null, states };
}
export const renderFetched = (date: string, states: Map<string, State>) => [date, ...[...states].map(([id, s]) => `${id}:${s}`)].join(" ");

// The notices whose text should be fetched now: an erratum with a PMID, no text in the entry, and
// never tried or due for a retry.
export function noticesDue(p: EntryPaths, m: Meta, retryAfterDays = settings().retry_after_days, now = new Date()): string[] {
  const { date, states } = parseFetched(m.corrections_fetched);
  const ids = [...new Set(m.corrections.filter((c) => c.type === "erratum_in" && c.pmid).map((c) => c.pmid!))];
  return ids.filter((id) => {
    if (existsSync(p.correction(id))) return false;
    const s = states.get(id);
    return s === undefined || s === "stored" /* its file is gone */ || (s === "retry" && daysSince(date ?? "", now) >= retryAfterDays);
  });
}

export type NoticeResult = { id: string; md: string; by: string } | { id: string; reason: string; final: boolean };

// One notice's text, without touching the entry.
export async function fetchNotice(id: string, of: { title: string; doi: string | null }, onAlert?: (message: string) => void, fetchXml: (pmid: string) => Promise<string> = fetchPubmedXml, cascade: typeof fulltextCascade = fulltextCascade): Promise<NoticeResult> {
  let xml: string;
  try { xml = await fetchXml(id); } catch (e) { return { id, reason: `pubmed: ${errMsg(e)}`, final: false }; }
  const r = parsePubmedXml(xml);
  if (!r) return { id, reason: "pmid not found", final: true };
  const paper: Paper = { title: r.title, pmid: r.pmid, pmcid: r.pmcid, doi: r.doi, headLine: headLine(r), abstract: null, noticeOf: of };
  const { hit, misses } = await cascade(paper, [], (e) => { if (e.ok === "alert") onAlert?.(e.message); });
  if (hit) return { id, md: hit.md, by: hit.tier };
  // PubMed sometimes carries the notice's text as its abstract.
  if (r.abstract.length) return { id, md: renderAbstractMd(r), by: "pubmed abstract" };
  const tried = misses.filter((x) => !x.skipped);
  return { id, reason: tried.map((x) => `${x.tier}: ${x.reason}`).join("; ") || "no source applies", final: tried.every((x) => isPermanent(x.reason, settings().retry_blocked)) };   // a source that does not apply (skipped) decides nothing
}

// Every due notice of the paper, at once. Started beside the paper's own full-text cascade; the
// entry is written afterwards (storeNotices), so the two never write the meta against each other.
export function fetchNotices(p: EntryPaths, m: Meta, onAlert?: (message: string) => void): Promise<NoticeResult[]> {
  const of = { title: m.title, doi: m.doi };
  return Promise.all(noticesDue(p, m).map((id) => fetchNotice(id, of, onAlert).catch((e): NoticeResult => ({ id, reason: errMsg(e), final: false }))));
}

// The fetched texts into the entry: the files, then the meta (its file list and what was tried).
export function storeNotices(p: EntryPaths, m: Meta, results: NoticeResult[], log?: (line: string) => void): Meta {
  if (!results.length) return m;
  const { states } = parseFetched(m.corrections_fetched);
  for (const r of results) {
    if ("md" in r) { writeAtomic(p.correction(r.id), r.md); states.set(r.id, "stored"); log?.(`correction pmid:${r.id} stored (${r.by})`); }
    else { states.set(r.id, r.final ? "final" : "retry"); log?.(`correction pmid:${r.id} not stored: ${r.reason}`); }
  }
  const next: Meta = { ...m, files: withCorrectionFiles(p, m.files), corrections_fetched: renderFetched(today(), states) };
  writeMeta(p, next);
  return next;
}
