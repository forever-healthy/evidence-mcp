import { fetch as undiciFetch } from "undici";
import { timeoutOr } from "./race.js";
import { contactEmail } from "./contact.js";
import { proxyAgent } from "./fetchproxy.js";
import { log } from "./log.js";
// One fetch helper for every tier: timeout, one retry on network errors,
// timeouts, 429 and 5xx; any other HTTP status is final. Returns the body as
// text. Errors carry the tier-neutral reason ("HTTP 403", "timeout", …).

const TIMEOUT_MS = 30_000;

// The User-Agent of a current desktop Chrome (its reduced form, as Chrome
// itself sends it) for page and file downloads — what a reader's browser sends;
// AI4L's fetch tier does the same. API calls keep LIBRARY_UA below.
export const CHROME_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36";
export const BROWSER_HEADERS = {
  "User-Agent": CHROME_UA,
  "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
  "Accept-Language": "en-US,en;q=0.9",
};

// Identifies the library honestly to every host, with the contact address.
export const LIBRARY_UA = `evidence-mcp (+https://github.com/forever-healthy/evidence-mcp; ${contactEmail()})`;

// A 4xx reason with the service's own code when the body carries one, e.g. Elsevier's
// <statusCode>AUTHENTICATION_ERROR</statusCode> ("HTTP 403 AUTHENTICATION_ERROR") —
// the bare status does not tell a bad key from a paywalled article.
export function httpReason(status: number, body: string): string {
  const m = body.length < 4000 && /<statusCode>([A-Z_]+)<\/statusCode>|"statusCode"\s*:\s*"([A-Z_]+)"/.exec(body);
  return m ? `HTTP ${status} ${m[1] ?? m[2]}` : `HTTP ${status}`;
}

export type Fetched = { bytes: Buffer; contentType: string; url: string };

// Binary fetch for the download tier: same retry rule, returns body, final
// URL after redirects and the Content-Type.
export const DOWNLOAD_HEADERS = { "User-Agent": CHROME_UA, "Accept": "application/pdf,text/html,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9" };

// HTTPS only (2026-11-13): an http:// URL is fetched as https://, never over plain
// HTTP; HTTPS failing is the error. Nearly every http:// URL is an old link in a
// metadata record whose site redirects to HTTPS anyway. A redirect down to plain
// HTTP is refused as well.
export const toHttps = (url: string) => url.replace(/^http:\/\//i, "https://");
export const PLAIN_HTTP = "redirected to plain http";
const isPlain = (url: string) => /^http:\/\//i.test(url);

// proxy: an HTTP forward proxy (http://host:port) the request goes through — a fetch-proxy stage (src/fetchproxy.ts).
// signal: cancels the request (a download stage decided by another request, src/race.ts).
export async function fetchBytes(url: string, headers: Record<string, string> = DOWNLOAD_HEADERS, proxy?: string, signal?: AbortSignal): Promise<Fetched> {
  url = toHttps(url);
  let last = "unknown error", finalUrl = "", lastBody = "", lastType = "";
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const init = { headers, signal: timeoutOr(TIMEOUT_MS, signal), redirect: "follow" as const };
      const res = proxy ? await undiciFetch(url, { ...init, dispatcher: proxyAgent(proxy) }) as unknown as Response : await fetch(url, init);
      if (res.url && isPlain(res.url)) throw Object.assign(new Error(`${PLAIN_HTTP} (${new URL(res.url).hostname})`), { final: true });
      if (res.ok) return { bytes: Buffer.from(await res.arrayBuffer()), contentType: res.headers.get("content-type") ?? "", url: res.url };
      lastBody = (await res.text().catch(() => "")).slice(0, 4000); lastType = res.headers.get("content-type") ?? "";
      last = res.status < 500 ? httpReason(res.status, lastBody) : `HTTP ${res.status}`;
      finalUrl = res.url;
      if (res.status !== 429 && res.status < 500) break;
    } catch (e) {
      if ((e as { final?: boolean }).final) throw e;   // a refused downgrade: no retry
      // "fetch failed" alone hides why: the cause's code says it (ECONNREFUSED, ENOTFOUND, a proxy's refusal).
      const code = (e as { cause?: { code?: string; message?: string } })?.cause;
      last = e instanceof Error && e.name === "TimeoutError" ? "timeout" : e instanceof Error ? e.message + (code?.code ? ` (${code.code})` : code?.message ? ` (${code.message})` : "") : String(e);
    }
    if (signal?.aborted) break;
    await new Promise((r) => setTimeout(r, 1500));
  }
  // The URL after redirects, for the next stage; the error body, for a service whose answer is its message.
  throw Object.assign(new Error(last), finalUrl ? { url: finalUrl } : {}, lastBody ? { body: lastBody, contentType: lastType } : {});
}

// NCBI's E-utilities allow 10 requests a second with an API key, 3 without, per key or IP — for the
// whole server, whatever runs at once (the evidence map's searches, library adds, batch fetches).
// Every E-utilities request takes the next free slot: starts at least 1/9 s apart (1/2.5 s without
// a key), a little under the limit (live 2026-11-21: 10 searches at once, one refused). A server
// that is not refused is never slower than that.
// Other server processes on the same key (the live hosts run several, #93) are not seen; NCBI's
// refusal (HTTP 429) is the only sign of them:
//  - the refused request waits a second and goes out again. NCBI counts per second: it states
//    "Retry-After: 2" with every refusal, but answers again after 0.9–1.3 s (measured 2026-11-29),
//    so a stated time counts only above 2 s. A request refused again waits 1, 2, 2, 4 s;
//  - this process's requests a second are cut to 0.7 of what they were, once for all requests
//    refused together (those that went out before the cut), and rise again by 1 a second every
//    4 s. Cut by a share, raised by a fixed step: processes sharing a key come
//    to equal shares of it, whichever was refused first;
//  - each cut is a line of the log ("backoff pubmed: …").
export const isNcbi = (url: string): boolean => { try { return new URL(url).hostname === "eutils.ncbi.nlm.nih.gov"; } catch { return false; } };
export const NCBI_CUT = 0.7, NCBI_RISE_PER_S = 0.25, NCBI_LEAST = 0.5;
let ncbiNext = 0, ncbiRate = 0, ncbiSince = 0, ncbiEpoch = 0;   // rate 0: the full rate
let ncbiNote: (line: string) => void = (line) => log("pubmed", null, line);
const ncbiFull = (env: NodeJS.ProcessEnv) => (env.FH_NCBI_API_KEY?.trim() ? 9 : 2.5);
// The requests a second now: what the last cut left, risen since.
const ncbiNow = (env: NodeJS.ProcessEnv, t: number): number => {
  const full = ncbiFull(env);
  if (!ncbiRate) return full;
  const r = ncbiRate + ((t - ncbiSince) / 1000) * NCBI_RISE_PER_S;
  if (r >= full) { ncbiRate = 0; return full; }
  return r;
};
// Waits for the request's slot; returns what ncbiRefused needs to tell requests refused together.
export async function ncbiTurn(env: NodeJS.ProcessEnv = process.env): Promise<number> {
  const now = Date.now(), at = Math.max(now, ncbiNext);
  ncbiNext = at + 1000 / ncbiNow(env, at);
  if (at > now) await new Promise((r) => setTimeout(r, at - now));
  return ncbiEpoch;
}
export const ncbiRefused = (epoch = ncbiEpoch, env: NodeJS.ProcessEnv = process.env, t = Date.now()): void => {
  if (epoch !== ncbiEpoch) return;   // went out before the last cut: refused together with the request that caused it
  const before = ncbiNow(env, t);
  ncbiRate = Math.max(NCBI_LEAST, before * NCBI_CUT); ncbiSince = t; ncbiEpoch++;
  const f = (n: number) => String(Math.round(n * 10) / 10);
  ncbiNote(`backoff pubmed: rate limit, ${f(ncbiRate)} requests a second (were ${f(before)})`);
};
export const ncbiSpacing = (env: NodeJS.ProcessEnv = process.env, t = Date.now()): number => 1000 / ncbiNow(env, t);   // tests
export const ncbiReset = (note?: (line: string) => void): void => { ncbiNext = 0; ncbiRate = 0; ncbiSince = 0; ncbiEpoch = 0; if (note) ncbiNote = note; };   // tests
// The wait before try n+1 after a refusal: 1, 1, 2, 2, 4 s with a little jitter; NCBI's Retry-After where it is above its usual 2 s.
export const ncbiWait = (attempt: number, retryAfter: string | null): number => {
  const s = Number(retryAfter);
  return Number.isFinite(s) && s > 2 ? Math.min(30_000, s * 1000) : ([1000, 1000, 2000, 2000][attempt] ?? 4000) * (1 + Math.random() * 0.2);
};

export async function fetchText(url: string, headers: Record<string, string> = {}): Promise<string> {
  let last = "unknown error";
  const ncbi = isNcbi(url);
  for (let attempt = 0; attempt < (ncbi ? 6 : 2); attempt++) {
    let retryAfter: string | null = null;
    try {
      const epoch = ncbi ? await ncbiTurn() : 0;
      const res = await fetch(url, { headers, signal: AbortSignal.timeout(TIMEOUT_MS), redirect: "follow" });
      if (res.ok) return await res.text();
      if (ncbi && res.status === 429) { ncbiRefused(epoch); retryAfter = res.headers.get("retry-after"); }
      last = res.status < 500 ? httpReason(res.status, await res.text().catch(() => "")) : `HTTP ${res.status}`;
      if (res.status !== 429 && res.status < 500) break;
    } catch (e) {
      last = e instanceof Error && e.name === "TimeoutError" ? "timeout" : e instanceof Error ? e.message : String(e);
    }
    await new Promise((r) => setTimeout(r, ncbi ? ncbiWait(attempt, retryAfter) : 1500));
  }
  throw new Error(last);
}
