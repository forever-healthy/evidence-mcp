// A key's rate limit, kept by every server on its own (#93). Several servers can run on one key
// and none knows the others, so the provider's answers are the only shared signal:
//  - a key starts with a few calls at once and doubles them with every round of answers (as many
//    answers as run at once) up to what its limits allow, so a server that begins does not open
//    hundreds of calls on a key others are using;
//  - a refusal (HTTP 429), which every provider gives. The key's calls at once are cut (halved,
//    or by a quarter once a full round of answers came since the last cut) and climb back one per
//    round to just under where the refusal came; there they stay for a while before one more is
//    tried; a refusal of that one more call takes only it back. So servers sharing a key each
//    settle on a share of it. The key pauses for the time the answer states (retry-after: a
//    used-up token or request rate). Where none is stated it does not pause: the limit on calls
//    at once (Anthropic: "concurrent requests … exceeded", measured 2026-11-29 at about 25 on a
//    pool key) states no time and needs none, fewer calls at once is the answer. Only when the
//    next refusal follows without a round of answers between them does the key pause: a second,
//    doubling up to 8;
//  - nothing of this costs time on a key that is not refused: no wait, no spacing;
//  - what is left of the limit, where the provider states it in its answers (Anthropic, and the
//    x-ratelimit-* headers of the OpenAI kind): below a tenth, new calls wait a moment, so the
//    servers on the key slow down before a refusal.
export type Headers = { get(name: string): string | null };

export const LOW = 0.1;          // "little left": under a tenth of the limit
export const LOW_WAIT_MS = 1000;
export const MAX_PAUSE_MS = 5 * 60_000;   // a stated time counts up to here
export const MAX_OWN_PAUSE_MS = 8000;      // none stated: none, then 1, 2, 4, 8 s while refusals follow each other
export const START = 16;                   // calls at once on a key that has not answered yet
export const HOLD = 20;                    // rounds just under the last refusal before one more call is tried

// [remaining, limit] header pairs: Anthropic's, then the OpenAI kind (OpenAI, Groq, Fireworks, …).
const PAIRS: [string, string][] = [
  ["anthropic-ratelimit-input-tokens-remaining", "anthropic-ratelimit-input-tokens-limit"],
  ["anthropic-ratelimit-requests-remaining", "anthropic-ratelimit-requests-limit"],
  ["anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-tokens-limit"],
  ["x-ratelimit-remaining-tokens", "x-ratelimit-limit-tokens"],
  ["x-ratelimit-remaining-requests", "x-ratelimit-limit-requests"],
];
// The smallest share of a limit that is left, 0–1; null: the answer states none.
export function leftOf(h: Headers): number | null {
  let least: number | null = null;
  for (const [rem, lim] of PAIRS) {
    const r = h.get(rem), l = h.get(lim);
    if (r === null || l === null || r === "" || l === "") continue;
    const left = Number(r) / Number(l);
    if (Number.isFinite(left) && left >= 0) least = least === null ? left : Math.min(least, left);
  }
  return least;
}
// How long a refusal asks to wait, in ms: retry-after-ms, or retry-after as seconds or a date; null: not stated.
export function retryAfterMs(h: Headers | null | undefined, now = Date.now()): number | null {
  if (!h) return null;
  const ms = Number(h.get("retry-after-ms") ?? NaN);
  if (Number.isFinite(ms) && ms >= 0) return ms;
  const ra = h.get("retry-after");
  if (!ra) return null;
  const s = Number(ra);
  if (Number.isFinite(s) && s >= 0) return s * 1000;
  const at = Date.parse(ra);
  return Number.isFinite(at) ? Math.max(0, at - now) : null;
}

export class Gate {
  busy = 0;
  until = 0;            // no new call before this time
  pauses = 0;           // back-offs (refusals that cut the calls at once), since the last report
  epoch = 0;            // counts the back-offs: a call that began before the last one belongs to it
  slowed = 0;           // waits for a nearly used-up limit, since the last report
  private allowed = START;   // calls at once, under the ceiling
  private starting = true;   // no refusal yet: doubling
  private roof = Number.POSITIVE_INFINITY;   // the calls at once the last refusal came at
  private held = 0;
  private trying = false;   // the one more call after the hold is out, unanswered yet
  private row = 0;       // refusals without a round of answers between them
  private round = true;  // a round of answers came since the last cut
  private ok = 0;
  constructor(private ceiling: number, private now: () => number = Date.now) {}

  get cap(): number { return Math.max(1, Math.floor(Math.min(this.allowed, this.ceiling))); }
  // The key's calls at once as its limits allow (the pool reads them from the answers).
  limit(n: number): void { this.ceiling = Math.max(1, n); }
  free(): boolean { return this.busy < this.cap && this.now() >= this.until; }

  // An answer's headers: little left of the limit → new calls wait a moment.
  seen(h: Headers): void {
    const left = leftOf(h);
    if (left === null || left >= LOW) return;
    const t = this.now();
    if (t >= this.until) this.slowed++;
    this.until = Math.max(this.until, t + LOW_WAIT_MS);
  }
  // An answer came: after as many as run at once (a round), one more may run.
  answered(): void {
    if (++this.ok < this.cap) return;
    this.ok = 0; this.row = 0; this.round = true; this.trying = false;
    if (this.allowed >= this.ceiling) return;
    if (this.starting) this.allowed = this.cap * 2;
    else if (this.cap + 1 < this.roof) this.allowed = this.cap + 1;
    else if (++this.held >= HOLD) { this.held = 0; this.roof = Number.POSITIVE_INFINITY; this.allowed = this.cap + 1; this.trying = true; }
  }
  // A rate-limit refusal of a call that began at `epoch` (the gate's, read when the call went out).
  // The first one of a call that began since the last back-off, outside a pause, is a new back-off:
  // it cuts the calls at once (the calls refused beside it belong to the same one) and returns a
  // line for the log.
  refused(wait: number | null, epoch = this.epoch): string | null {
    const t = this.now(), fresh = epoch === this.epoch && t >= this.until, before = this.cap;
    if (!fresh) { if (wait !== null) this.until = Math.max(this.until, t + Math.min(MAX_PAUSE_MS, wait)); return null; }
    this.row++; this.pauses++; this.epoch++; this.ok = 0; this.held = 0; this.starting = false; this.roof = before;
    // the one more call tried after the hold: only it is taken back
    this.allowed = Math.max(1, this.trying ? before - 1 : before * (this.round ? 0.75 : 0.5));
    this.round = false; this.trying = false;
    const ms = wait !== null ? Math.min(MAX_PAUSE_MS, wait) : this.row < 2 ? 0 : Math.min(MAX_OWN_PAUSE_MS, 1000 * 2 ** (this.row - 2));
    this.until = Math.max(this.until, t + ms);
    const s = Math.ceil((this.until - t) / 1000);
    return `${s > 0 ? `paused ${s} s, then ` : ""}${this.cap} calls at once (were ${before})`;
  }
  // What happened since the last report, for one log line; "" when nothing did.
  report(): string {
    const s = [this.pauses ? `${this.pauses} backoff${this.pauses > 1 ? "s" : ""}` : "", this.slowed ? `slowed ${this.slowed}×` : ""].filter(Boolean).join(", ");
    this.pauses = 0; this.slowed = 0;
    return s;
  }
}
